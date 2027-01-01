#!/usr/bin/env python3
"""
geminidock.py — GeminiDock 的 Windows 版本：把浏览器里的 Gemini 网页版当作零弹窗后台子代理。

用法:
  geminidock --dir <项目文件夹> --brief <任务书.md> [--timeout 分钟] [--attach 文件 ...] [--model 名称]
  geminidock --dir <项目文件夹> --conv-id <会话ID> --brief <追问.md>     # 在同一对话里追问
  geminidock login          在独立浏览器配置里登录 Gemini（只需一次）
  geminidock check          自检：浏览器、登录态、页面结构
  geminidock status [--all] [--json]
  geminidock close          关闭后台浏览器
  geminidock version

退出码（沿用原版 macOS 版的编号习惯）:
  0 成功；2 参数错误；11 浏览器不可用/未登录/页面异常；13 对话不存在；
  14 发送失败；124 超时；130 中断
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import itertools
import json
import math
import os
import sys
import time
import uuid
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

VERSION = "0.11.0-win"

# --------------------------------------------------------------------------- #
# 配置（均可用环境变量覆盖）
# --------------------------------------------------------------------------- #


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


BASE_URL = os.environ.get("GEMINIDOCK_BASE_URL", "https://gemini.google.com").strip().rstrip("/")
DEBUG_PORT = int(os.environ.get("GEMINIDOCK_PORT", "18766"))
HEADLESS = not _env_flag("GEMINIDOCK_HEADFUL", False)

_STATE_ENV = os.environ.get("GEMINIDOCK_STATE_DIR") or os.environ.get("GEMINI_APP_RUN_STATE_DIR")
if _STATE_ENV and _STATE_ENV.strip():
    STATE_DIR = Path(_STATE_ENV.strip())
elif os.name == "nt":
    STATE_DIR = Path(os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")) / "GeminiDock-Win"
else:
    STATE_DIR = Path.home() / ".local" / "share" / "geminidock-win"

PROFILE_DIR = Path(os.environ.get("GEMINIDOCK_PROFILE_DIR") or (STATE_DIR / "chrome-profile"))
TASKS_DIR = STATE_DIR / "tasks"
LOCK_FILE = STATE_DIR / "dispatch.lock"
LOG_FILE = STATE_DIR / "geminidock.log"

DEFAULT_TIMEOUT_MIN = 15.0
DEFAULT_POLL_SEC = 1.0
MODEL_NAMES_HINT = "如 Fast / Thinking / Pro，或界面显示的模型名（实验性，失败时沿用当前界面模型）"


def _reconfigure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def eprint(*args, **kwargs) -> None:
    print(*args, file=sys.stderr, **kwargs)


def log_line(text: str) -> None:
    """同时写 stderr（人看）和日志文件（排查用）。"""
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {text}"
    eprint(text)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# 状态与工具函数
# --------------------------------------------------------------------------- #


def ensure_state_dirs() -> None:
    for d in (STATE_DIR, TASKS_DIR, STATE_DIR / "mcp-briefs", STATE_DIR / "mcp-logs"):
        d.mkdir(parents=True, exist_ok=True)


def pid_alive(pid: int) -> bool:
    """跨平台进程存活判断。注意：Windows 上 os.kill(pid, 0) 会直接杀掉进程，绝不能用。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        handle = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED：进程存在但无权限
        try:
            code = ctypes.c_ulong(0)
            if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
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


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_TMP_SEQ = itertools.count(1)


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _atomic_write_text(path: Path, text: str) -> None:
    """同目录唯一临时文件 + os.replace 原子落盘；失败清理残留临时文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{next(_TMP_SEQ)}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def save_json(path: Path, data: dict) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def fmt_duration(sec: float) -> str:
    sec = max(0.0, float(sec))
    if sec < 60:
        return f"{sec:.0f}秒"
    if sec < 3600:
        return f"{sec / 60:.1f}分钟"
    return f"{sec / 3600:.1f}小时"


def create_task_dir(project_dir: Path) -> tuple[str, Path]:
    """时间戳便于阅读，UUID 保证跨项目、进程和状态目录的全局唯一性。"""
    base = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    task_root = project_dir / ".gemini-task"
    task_root.mkdir(parents=True, exist_ok=True)
    while True:
        candidate = f"{base}-{uuid.uuid4().hex}"
        task_dir = task_root / candidate
        try:
            task_dir.mkdir(parents=False, exist_ok=False)
            return candidate, task_dir
        except FileExistsError:
            continue


def check_result_done(result_path: Path) -> tuple[bool, str]:
    if not result_path.exists() or not result_path.is_file():
        return False, "result.md 尚未生成"
    try:
        text = result_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, f"读取 result.md 失败：{exc}"
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False, "result.md 已创建但内容为空"
    last = lines[-1]
    if last.strip("`*_ \t\r") == "DONE":
        return True, "DONE"
    return False, f"result.md 已生成但尚未写完（当前末行：{last[:60]}）"


MAYBE_SENT_DIR = STATE_DIR / "maybe-sent"


def _maybe_sent_path(project_dir: Path) -> Path:
    import hashlib

    key = os.path.normcase(str(Path(project_dir).resolve()))
    return MAYBE_SENT_DIR / (hashlib.sha1(key.encode("utf-8")).hexdigest()[:16] + ".json")


def load_maybe_sent(project_dir: Path) -> dict:
    return read_json(_maybe_sent_path(project_dir))


def mark_maybe_sent(project_dir: Path, task_id: str, kind: str, conv_id: str, error: str) -> None:
    """记录某目录上「发送未确认（MAYBE_SENT）」的拦截标记：跨调用防重派，直到用户 dismiss 或原任务确认完成。"""
    with contextlib.suppress(OSError):
        p = _maybe_sent_path(project_dir)
        p.parent.mkdir(parents=True, exist_ok=True)
        save_json(
            p,
            {
                "dir": str(Path(project_dir).resolve()),
                "task_id": task_id,
                "kind": kind,
                "conv_id": conv_id,
                "created_at": time.time(),
                "error": error,
            },
        )


def clear_maybe_sent(project_dir: Path) -> bool:
    p = _maybe_sent_path(project_dir)
    if p.exists():
        with contextlib.suppress(OSError):
            p.unlink()
        return True
    return False


def cmd_dismiss_maybe_sent(args) -> int:
    """清除 MAYBE_SENT 跨调用防重派拦截（指定 --dir 清该目录，省略则清全部）。"""
    ensure_state_dirs()
    cleared = 0
    target = ""
    if getattr(args, "dir", None):
        p = Path(args.dir).expanduser().resolve()
        target = str(p)
        if clear_maybe_sent(p):
            cleared = 1
    elif MAYBE_SENT_DIR.is_dir():
        for f in MAYBE_SENT_DIR.glob("*.json"):
            with contextlib.suppress(OSError):
                f.unlink()
                cleared += 1
    payload = {"ok": True, "cleared": cleared, "dir": target}
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"已清除 MAYBE_SENT 防重派拦截 {cleared} 条" + (f"（{target}）" if target else ""))
    return 0


@contextlib.contextmanager
def dispatch_lock(owner: str, timeout_sec: float, log=eprint):
    """基于 O_EXCL 的跨进程派发锁：同一时刻只允许一个任务占用浏览器。"""
    ensure_state_dirs()
    start = time.monotonic()
    notified = False
    token = uuid.uuid4().hex
    while True:
        try:
            fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            info: dict = {}
            try:
                info = json.loads(LOCK_FILE.read_text(encoding="utf-8") or "{}")
            except Exception:
                info = {}
            holder_pid = int(info.get("pid") or 0)
            stale = False
            if holder_pid and not pid_alive(holder_pid):
                stale = True
            elif not holder_pid:
                try:
                    stale = (time.time() - LOCK_FILE.stat().st_mtime) > 30
                except OSError:
                    stale = False
            if stale:
                with contextlib.suppress(OSError):
                    LOCK_FILE.unlink()
                continue
            if time.monotonic() - start > timeout_sec:
                raise TimeoutError(f"等待派发锁超时（当前占用者：{info.get('owner') or info.get('task_id') or '未知'}）")
            if not notified:
                log(f"浏览器正被另一任务占用（{info.get('task_id') or '未知任务'}），排队等待…")
                notified = True
            time.sleep(0.5)
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"pid": os.getpid(), "owner": owner, "task_id": owner, "since": time.time(), "token": token}, fh)
        break
    try:
        yield
    finally:
        # 仅释放本进程持有的锁，避免误删已被其它任务重新获取的新锁
        try:
            info = json.loads(LOCK_FILE.read_text(encoding="utf-8") or "{}")
        except Exception:
            info = {}
        if info.get("pid") == os.getpid() and info.get("token") == token:
            with contextlib.suppress(OSError):
                LOCK_FILE.unlink()


# --------------------------------------------------------------------------- #
# 提示词构造（Gemini 网页版无法直接读写本地磁盘，所有材料内联进对话）
# --------------------------------------------------------------------------- #


def build_dispatch_prompt(project_dir: Path, task_id: str, brief_text: str, attach: list[str]) -> str:
    attach_note = ""
    if attach:
        names = "、".join(Path(p).name for p in attach)
        attach_note = f"随本次消息一起上传的附件：{names}。请结合附件内容完成任务。\n"
    return (
        "你是宿主程序派发的后台子代理，需要独立完成下面这项位于本机项目目录中的任务。\n"
        "你无法访问该磁盘目录：完成任务所需的全部背景与本任务书都在下面给出，"
        "成果请直接、完整地写在这条回复里，由宿主程序落盘保存为项目的 result.md。\n\n"
        f"项目目录：{project_dir}\n"
        f"任务 ID：{task_id}\n"
        f"{attach_note}\n"
        "========== 任务书 brief.md 开始 ==========\n"
        f"{brief_text.rstrip()}\n"
        "========== 任务书 brief.md 结束 ==========\n\n"
        "执行要求：\n"
        "1. 这是独立的新任务，请忽略任何此前对话的历史内容；不要反问，不要等待确认，不要索取本地文件。\n"
        "2. 直接在回复中输出完整、可直接使用的最终成果（Markdown）。代码要完整可运行，不要用省略号代替。\n"
        "3. 不要输出寒暄、思考过程或过程说明，回复正文即成果本身。\n"
    )


def build_followup_prompt(project_dir: Path, task_id: str, conv_id: str, followup_text: str, attach: list[str]) -> str:
    attach_note = ""
    if attach:
        names = "、".join(Path(p).name for p in attach)
        attach_note = f"随本次消息一起上传的附件：{names}。\n"
    return (
        "【追问 · 同一任务继续】沿用本对话此前的上下文，完成下面的新要求。\n"
        f"项目目录：{project_dir}\n"
        f"任务 ID：{task_id}\n"
        f"{attach_note}\n"
        "========== 追问内容开始 ==========\n"
        f"{followup_text.rstrip()}\n"
        "========== 追问内容结束 ==========\n\n"
        "执行要求：\n"
        "1. 直接在回复中输出本次追问对应的完整最终成果（Markdown），宿主程序会把这条回复保存为新的 result.md。\n"
        "2. 不要反问，不要等待确认，不要输出寒暄或过程说明；代码要完整可运行，不要省略。\n"
    )


# --------------------------------------------------------------------------- #
# 浏览器会话
# --------------------------------------------------------------------------- #


def build_task_prompt(project_dir: Path, mount_dir: str, task_id: str) -> str:
    """任务模式 + 已连接文件夹的开场指令（沿用原版 macOS 版措辞：让 Gemini 自己读 brief.md、写 result.md）。"""
    proj_canon = os.path.realpath(str(project_dir))
    mount_canon = os.path.realpath(mount_dir) if mount_dir else proj_canon
    if os.path.normcase(mount_canon) == os.path.normcase(proj_canon):
        return (
            f"读 .gemini-task/{task_id}/brief.md 照做（工作目录 {proj_canon}），"
            f"分批写同目录 result.md，每做完一项追加，全部做完最后一行写 DONE；"
            f"回合要结束前先写当前进度（未全部完成不要写 DONE）。"
            f"（独立新任务：忽略本对话此前所有历史消息，仅按本次 brief.md 执行）"
        )
    rel_dir = os.path.relpath(proj_canon, mount_canon).replace("\\", "/")
    rel_task = f"{rel_dir}/.gemini-task/{task_id}"
    return (
        f"项目工作目录是 {rel_dir}（绝对路径 {proj_canon}），仅在该目录内读写。"
        f"读 {rel_task}/brief.md 照做，分批写同目录 {rel_task}/result.md，"
        f"每做完一项追加，全部做完最后一行写 DONE；回合要结束前先写当前进度（未全部完成不要写 DONE）。"
        f"（独立新任务：忽略本对话此前所有历史消息，仅按本次 brief.md 执行）"
    )


def build_task_followup_prompt(project_dir: Path, mount_dir: str, task_id: str, origin_task_id: str = "", *, inplace: bool = False) -> str:
    """任务模式追问提示词。

    inplace=True：在上一轮任务对话里原地续聊（沿用对话上下文，并指向上一轮 result.md）；
    inplace=False：新开任务对话时的措辞（独立新任务，仅按本轮 brief 与上一轮结果文件执行）。"""
    proj_canon = os.path.realpath(str(project_dir))
    mount_canon = os.path.realpath(mount_dir) if mount_dir else proj_canon
    same = os.path.normcase(mount_canon) == os.path.normcase(proj_canon)
    rel_dir = "" if same else os.path.relpath(proj_canon, mount_canon).replace("\\", "/")
    if origin_task_id:
        prev = f"{rel_dir}/.gemini-task/{origin_task_id}/result.md" if rel_dir else f".gemini-task/{origin_task_id}/result.md"
        if inplace:
            head = f"【追问·上一轮任务的后续】这是对上一轮任务（任务 ID：{origin_task_id}）的追问（沿用本对话上下文），上一轮结果在 {prev}，需要时请自行读取它了解上下文。\n"
        else:
            head = f"【追问·新一轮任务】这是对上一轮任务（任务 ID：{origin_task_id}）的追问，上一轮结果在 {prev}，需要时请自行读取它了解上下文。\n"
    else:
        head = "【追问·上一轮任务的后续】\n" if inplace else "【追问·新一轮任务】\n"
    tail = "（沿用本对话上下文；同时以本轮 brief 与上一轮结果文件为准）" if inplace else "（独立新任务：忽略本对话此前所有历史消息，仅按本次 brief 与上一轮结果文件执行）"
    if same:
        return (
            f"{head}请继续完成本轮任务：读 .gemini-task/{task_id}/brief.md 照做（工作目录 {proj_canon}），"
            f"分批写同目录 .gemini-task/{task_id}/result.md，每做完一项追加，全部做完最后一行写 DONE；"
            f"回合要结束前先写当前进度（未全部完成不要写 DONE）。"
            f"{tail}"
        )
    rel_task = f"{rel_dir}/.gemini-task/{task_id}"
    return (
        f"{head}请继续完成本轮任务：项目工作目录是 {rel_dir}（绝对路径 {proj_canon}），仅在该目录内读写。"
        f"读 {rel_task}/brief.md 照做，分批写同目录 {rel_task}/result.md，"
        f"每做完一项追加，全部做完最后一行写 DONE；回合要结束前先写当前进度（未全部完成不要写 DONE）。"
        f"{tail}"
    )


def open_web(page_url_prefix: str):
    """确保浏览器在运行并把调试会话挂到 Gemini 页面。返回 (cdp, web, launched)。"""
    import gd_cdp
    from gd_web import GeminiWeb

    browser, launched = gd_cdp.ensure_browser(DEBUG_PORT, PROFILE_DIR, headless=HEADLESS, start_url="about:blank")
    last_err: Exception | None = None
    for _ in range(3):
        try:
            cdp = gd_cdp.attach_page(DEBUG_PORT, page_url_prefix, create_url=page_url_prefix)
            web = GeminiWeb(cdp, port=DEBUG_PORT, prefix=page_url_prefix)
            return cdp, web, launched
        except Exception as exc:  # 目标可能刚被关掉，重试
            last_err = exc
            time.sleep(0.6)
    raise RuntimeError(f"无法附着到浏览器页面：{last_err}")


def split_attachments(raw: list[str] | None) -> list[str]:
    out: list[str] = []
    for item in raw or []:
        for part in str(item).split(";"):
            p = part.strip().strip('"')
            if not p:
                continue
            pp = Path(p).expanduser()
            out.append(str(pp.resolve()))
    return out


# --------------------------------------------------------------------------- #
# 子命令实现
# --------------------------------------------------------------------------- #


_BACKEND_ALIASES = {
    "web": "web", "chrome": "web", "browser": "web",
    "native": "native", "app": "native", "exe": "native", "desktop": "native", "gemini": "native",
}


def requested_backend(raw) -> str:
    val = (raw or os.environ.get("GEMINIDOCK_BACKEND") or "auto").strip().lower()
    if val in ("", "auto"):
        return "auto"
    if val in _BACKEND_ALIASES:
        return _BACKEND_ALIASES[val]
    eprint(f"警告：未知后端 {raw!r}，按 auto 处理（可选 native / web）")
    return "auto"


def resolve_backend(raw) -> str:
    """auto：装了 Gemini Windows 应用就优先走原生应用（Gemini.exe / UIA），否则走网页版。"""
    req = requested_backend(raw)
    if req != "auto":
        return req
    try:
        from gd_native import native_available

        if native_available():
            return "native"
    except Exception:
        pass
    return "web"


def _run_web(task_id, prompt, attach, conv_id, timeout_sec, args, update, log_line) -> dict:
    from gd_web import WebError

    log_line(f"[{task_id}] 连接 Gemini 网页（{'无头' if HEADLESS else '有头'}模式，端口 {DEBUG_PORT}）…")
    try:
        cdp, web, _ = open_web(f"{BASE_URL}/")
    except Exception as exc:
        raise WebError(f"浏览器不可用：{exc}") from exc
    try:
        if conv_id and conv_id.startswith("local-"):
            origin_tid = conv_id[len("local-"):]
            log_line(f"[{task_id}] 沿用当前标签页上的对话（本机会话 {conv_id}），校验身份…")
            web.open_existing_conversation(f"任务 ID：{origin_tid}", timeout=min(30.0, timeout_sec))
        elif conv_id:
            log_line(f"[{task_id}] 打开已有对话 {conv_id} 并等待历史加载…")
            web.open_conversation(BASE_URL, conv_id, timeout=min(45.0, timeout_sec))
        else:
            log_line(f"[{task_id}] 新建对话…")
            web.open_new_chat(BASE_URL, timeout=min(45.0, timeout_sec))
        update(status="running", running_at=time.time())

        def on_sent(st: dict) -> None:
            cid = st.get("convId") or st.get("conv_id") or ""
            if cid:
                update(conv_id=cid)
            log_line(f"[{task_id}] 提示词已送达" + (f"（conv_id={cid}）" if cid else ""))

        try:
            probe = web.state()
            if probe.get("guest"):
                log_line(f"[{task_id}] 提示：当前 Gemini 为访客模式（未登录）；对话只保留在这个标签页，重启或新建对话后无法找回。")
        except Exception:
            pass
        return web.ask(
            prompt,
            attach=attach,
            model=(args.model or "").strip(),
            timeout_sec=timeout_sec,
            stable_sec=1.6,
            poll_sec=float(args.poll or DEFAULT_POLL_SEC),
            on_sent=on_sent,
            log=lambda m: log_line(f"[{task_id}] {m}"),
        )
    finally:
        with contextlib.suppress(Exception):
            cdp.close()


def _mount_for_dir(project_dir: Path) -> str:
    """返回包含 project_dir 的已连接文件夹（按当前激活账号隔离；最长前缀匹配），没有则返回空串。"""
    try:
        from gd_native import resolve_mount

        return str(resolve_mount(str(project_dir)).get("mount_dir") or "")
    except Exception:
        return ""


def _record_probe_metric(elapsed: float, ok: bool = True) -> None:
    """记录一次 native 附着/首读耗时，供长任务自愈的慢判定使用。"""
    with contextlib.suppress(Exception):
        import gd_heal

        gd_heal.record_metric("probe", elapsed, ok=ok)


def build_task_continue_prompt(project_dir: Path, mount_dir: str, task_id: str) -> str:
    """任务模式「对话提前停顿」后的续跑指令：新开任务对话，指向同一任务目录接着补全。"""
    proj_canon = os.path.realpath(str(project_dir))
    mount_canon = os.path.realpath(mount_dir) if mount_dir else proj_canon
    same = os.path.normcase(mount_canon) == os.path.normcase(proj_canon)
    rel_dir = "" if same else os.path.relpath(proj_canon, mount_canon).replace("\\", "/")
    task_rel = f"{rel_dir}/.gemini-task/{task_id}" if rel_dir else f".gemini-task/{task_id}"
    return (
        f"【续跑】继续完成之前未完成的任务（任务 ID：{task_id}）。"
        f"先读 {task_rel}/brief.md 和已经写好的 {task_rel}/result.md，"
        f"不要重复已完成的内容，把剩余项做完并更新 {task_rel}/result.md，全部做完最后一行写 DONE。"
        f"（独立新任务：忽略本对话此前所有历史消息，仅按 brief.md 与已有 result.md 续做）"
    )


def _run_quality_gate(gem, *, task_id, result_path: Path, brief_path: Path, project_dir: Path, native_task: bool, native_mount: str, want_model: str, args, timeout_sec: float, log_line) -> dict:
    """交回自检（--quality-gate）：机检 result.md，不达标时自动追问补全（最多 2 轮），仍不达标降级为 状态: partial。"""
    import gd_quality as gq

    poll = max(0.3, float(getattr(args, "poll", 0) or DEFAULT_POLL_SEC))
    rounds = 0
    issues: list[str] = []
    while True:
        ok, issues = gq.check_result_quality(result_path, brief_path, project_dir)
        if ok:
            if rounds:
                log_line(f"[{task_id}] 交回自检通过（追问 {rounds} 轮后满足规范）")
            return {"enabled": True, "passed": True, "rounds": rounds, "issues": [], "downgraded": False}
        if rounds >= gq.MAX_QUALITY_FOLLOWUPS:
            gq.downgrade_result_to_partial(result_path, issues)
            log_line(f"[{task_id}] [自动自检降级] 追问 {rounds} 轮后仍未满足：{'；'.join(issues)}；已将 result.md 首行降级为「状态: partial」并追加未过项说明")
            return {"enabled": True, "passed": False, "rounds": rounds, "issues": issues, "downgraded": True}
        rounds += 1
        log_line(f"[{task_id}] 交回自检未过（{'；'.join(issues)}），追问第 {rounds}/{gq.MAX_QUALITY_FOLLOWUPS} 轮…")
        gq.strip_trailing_done(result_path)
        q_timeout = min(max(60.0, timeout_sec), 600.0)
        if native_task:
            gem.new_chat(timeout=min(30.0, q_timeout))
            gem.setup_task_chat(native_mount)
            if want_model:
                from gd_web import SendFailed

                try:
                    gem.set_model(want_model, log=lambda m: log_line(f"[{task_id}] {m}"))
                except PageNotReady as exc:
                    raise SendFailed(f"切换模型失败（{want_model}）：{exc}") from exc
            qprompt = gq.build_quality_followup_prompt(project_dir, native_mount, task_id, issues, rounds)
            gem.ask_task(
                qprompt,
                result_path,
                timeout_sec=q_timeout,
                poll_sec=max(0.5, poll),
                log=lambda m: log_line(f"[{task_id}] {m}"),
            )
        else:
            qprompt = gq.build_quality_followup_chat_prompt(project_dir, task_id, issues, rounds)
            qres = gem.ask(
                qprompt,
                timeout_sec=q_timeout,
                stable_sec=2.0,
                poll_sec=poll,
                log=lambda m: log_line(f"[{task_id}] {m}"),
                marker=f"任务 ID：{task_id}",
            )
            reply = (qres.get("text") or "").strip()
            if not reply:
                from gd_web import SendFailed

                raise SendFailed("质量门追问后 Gemini 返回空回答")
            result_path.write_text(reply + "\n\nDONE\n", encoding="utf-8")


def _run_native(task_id, prompt, attach, conv_id, timeout_sec, args, update, log_line, *, result_path=None, native_task=False, native_mount="", inplace_prompt: str = "") -> dict:
    from gd_native import NativeGemini
    from gd_web import ConvNotFound, PageNotReady, SessionSetupError, TaskStalled, WebError

    if attach:
        log_line(f"[{task_id}] [警告] 原生后端当前版本不支持 --attach，附件未上传")
    want_model = (
        (args.model or "").strip()
        or (os.environ.get("GEMINIDOCK_MODEL") or "").strip()
        or (os.environ.get("GEMINI_APP_DEFAULT_MODEL") or "").strip()
    )

    # 长任务自愈：派发/追问开始前检查 Gemini 应用健康度与运行时长，必要时自动重启（含冷启动兜底）
    try:
        import gd_heal

        heal = gd_heal.maybe_auto_restart(
            trigger="followup" if conv_id else "dispatch",
            log=lambda m: log_line(f"[{task_id}] {m}"),
        )
        if heal.get("restarted"):
            update(app_restart=heal)
    except Exception as exc:  # noqa: BLE001
        log_line(f"[{task_id}] [自愈] 自检异常（忽略）：{exc}")

    log_line(f"[{task_id}] 连接 Gemini 桌面应用（Gemini.exe / UI Automation）…")
    gem = NativeGemini(log=lambda m: log_line(f"[{task_id}] {m}"))
    _t_conn = time.monotonic()
    try:
        gem.connect(launch=True, timeout=45.0)
    except WebError:
        _record_probe_metric(time.monotonic() - _t_conn, ok=False)
        raise
    except Exception as exc:
        _record_probe_metric(time.monotonic() - _t_conn, ok=False)
        raise WebError(f"Gemini 桌面应用不可用：{exc}") from exc
    _record_probe_metric(time.monotonic() - _t_conn, ok=True)

    def on_sent(st: dict) -> None:
        cid = f"app-{task_id}"
        update(conv_id=cid)
        log_line(f"[{task_id}] 提示词已送达（conv_id={cid}）")

    # 后台模式：整个派发过程只进入一次后台会话——窗口贴底显示（不抢前台、不激活），结束后恢复最小化并把前台还给用户
    cm = gem._temporarily_visible() if gem._bg_enabled() else contextlib.nullcontext()
    with cm:
        try:
            if conv_id and conv_id.startswith("app-"):
                origin = conv_id[len("app-"):]
                if native_task:
                    # 优先在上一轮任务对话里原地续聊（应用当前版本任务完成后通常仍保持会话与文件夹附加）；
                    # 仅当无法校验上一轮对话/任务模式/文件夹附加失败时，回退为新开任务对话 + 上一轮 result.md 作为上下文
                    origin_meta = {}
                    with contextlib.suppress(Exception):
                        origin_meta = read_json(TASKS_DIR / f"{origin}.json")
                    origin_title = str((origin_meta or {}).get("conv_title") or "").strip()
                    inplace = False
                    try:
                        log_line(f"[{task_id}] 任务模式追问：尝试在上一轮任务对话（{origin}）里原地续聊…")
                        gem.resume_task_conversation(
                            f"任务 ID：{origin}",
                            native_mount,
                            title=origin_title,
                            timeout=min(20.0, timeout_sec),
                            log=lambda m: log_line(f"[{task_id}] {m}"),
                        )
                        inplace = True
                    except Exception as exc:  # noqa: BLE001
                        log_line(
                            f"[{task_id}] 上一轮任务对话无法原地续聊（{exc}），回退为新开任务对话"
                            f"（以上一轮 {origin} 的 result.md 作为上下文）…"
                        )
                        gem.new_chat(timeout=min(30.0, timeout_sec))
                        log_line(f"[{task_id}] 切换到任务模式并附加已连接文件夹 {native_mount} …")
                        gem.setup_task_chat(native_mount)
                    update(followup_inplace=inplace)
                    if inplace and inplace_prompt:
                        prompt = inplace_prompt
                        with contextlib.suppress(OSError):
                            (Path(str(result_path)).parent / "prompt.md").write_text(prompt, encoding="utf-8")
                else:
                    log_line(f"[{task_id}] 沿用 Gemini 应用内当前对话（{conv_id}），校验身份…")
                    gem.verify_fingerprint(f"任务 ID：{origin}", timeout=min(20.0, timeout_sec))
            elif conv_id:
                raise ConvNotFound(
                    f"会话 {conv_id} 是网页后端（chrome）产生的句柄，不是原生应用后端的 app-<task_id>；"
                    "续聊请加 --backend web，或重新 dispatch 一个 native 任务。"
                )
            else:
                log_line(f"[{task_id}] 在 Gemini 应用中新建对话…")
                gem.new_chat(timeout=min(30.0, timeout_sec))
                if native_task:
                    log_line(f"[{task_id}] 切换到任务模式并附加已连接文件夹 {native_mount} …")
                    gem.setup_task_chat(native_mount)
                else:
                    gem.enter_chat_mode()
        except PageNotReady as exc:
            # 新建对话 / 切换任务模式 / 附加文件夹失败 → 对齐原版退出码 12（会话或任务模式异常）
            raise SessionSetupError(str(exc)) from exc

        model_label = ""
        if want_model:
            log_line(f"[{task_id}] 切换模型 → {want_model} …")
            try:
                model_label = gem.set_model(want_model, log=lambda m: log_line(f"[{task_id}] {m}"))
            except PageNotReady as exc:
                # 切换失败直接退出 14（SendFailed），不再按原模型误发
                from gd_web import SendFailed

                raise SendFailed(f"切换模型失败（{want_model}）：{exc}") from exc
            update(model_label=model_label, model_tier=model_label, model_readable=bool(model_label))

        update(status="running", running_at=time.time(), ui="native-task" if native_task else "native")
        poll = max(0.3, float(args.poll or DEFAULT_POLL_SEC))
        steer_file = (getattr(args, "steer_file", None) or "").strip()
        project_dir_p = Path(str(result_path)).resolve().parent.parent.parent
        brief_path_p = Path(str(result_path)).parent / "brief.md"
        if native_task:
            def _ask_task_once(_prompt, _on_sent):
                return gem.ask_task(
                    _prompt,
                    result_path,
                    timeout_sec=timeout_sec,
                    poll_sec=max(0.5, poll),
                    on_sent=_on_sent,
                    log=lambda m: log_line(f"[{task_id}] {m}"),
                    steer_file=steer_file,
                )

            try:
                res = _ask_task_once(prompt, on_sent)
            except TaskStalled as exc:
                # 对话提前停顿：自动续跑 1 次（新开任务对话，指向同一任务目录/已完成部分）；再停顿则抛 16 交回
                log_line(f"[{task_id}] 对话提前停顿（{exc}），自动续跑 1 次…")
                update(continue_count=1)
                gem.new_chat(timeout=min(30.0, timeout_sec))
                gem.setup_task_chat(native_mount)
                if want_model:
                    with contextlib.suppress(Exception):
                        gem.set_model(want_model, log=lambda m: log_line(f"[{task_id}] {m}"))
                cont_prompt = build_task_continue_prompt(project_dir_p, native_mount, task_id)
                res = _ask_task_once(cont_prompt, None)
        else:
            res = gem.ask(
                prompt,
                timeout_sec=timeout_sec,
                stable_sec=2.0,
                poll_sec=poll,
                on_sent=on_sent,
                log=lambda m: log_line(f"[{task_id}] {m}"),
                marker=f"任务 ID：{task_id}",
                steer_file=steer_file,
            )
        # 确保 result.md 已落盘（交回自检要读取；任务模式由 Gemini 自己写，对话模式由宿主写）
        rp = Path(str(result_path))
        if not res.get("already_written"):
            rp.write_text((res.get("text") or "").strip() + "\n\nDONE\n", encoding="utf-8")
            res["already_written"] = True
        # 交回自检（--quality-gate / 环境变量 / 任务书「状态: ok|partial|blocked」约定）
        try:
            import gd_quality as gq

            quality_on = gq.should_enable_quality_gate(args, brief_path_p)
        except Exception:  # noqa: BLE001
            quality_on = False
        if quality_on:
            qinfo = _run_quality_gate(
                gem,
                task_id=task_id,
                result_path=rp,
                brief_path=brief_path_p,
                project_dir=project_dir_p,
                native_task=native_task,
                native_mount=native_mount,
                want_model=want_model,
                args=args,
                timeout_sec=timeout_sec,
                log_line=log_line,
            )
            res["quality_gate"] = qinfo
            update(
                quality_gate=True,
                quality_passed=bool(qinfo.get("passed")),
                quality_rounds=int(qinfo.get("rounds") or 0),
            )
            if qinfo.get("downgraded"):
                update(quality_downgraded=True, quality_issues=qinfo.get("issues") or [])
            # 最终 result.md 为准（质量门可能已追问补全或降级改写）
            with contextlib.suppress(OSError):
                final_txt = rp.read_text(encoding="utf-8", errors="replace")
                flines = final_txt.rstrip().splitlines()
                while flines and not flines[-1].strip():
                    flines.pop()
                if flines and flines[-1].strip().strip("`*_ \t\r") == "DONE":
                    flines.pop()
                body = "\n".join(flines).strip()
                if body:
                    res["text"] = body + "\n"
        res["conv_id"] = f"app-{task_id}"
        if model_label:
            res["model_label"] = model_label
        conv_title = (getattr(args, "conv_title", None) or "").strip()[:28]
        if conv_title:
            try:
                actual = gem.rename_conversation(conv_title)
                res["conv_title"] = actual
                log_line(f"[{task_id}] 会话已重命名为「{actual}」")
            except Exception as exc:  # noqa: BLE001
                log_line(f"[{task_id}] [警告] 会话重命名失败（不影响任务结果）：{exc}")
    return res


def cmd_models(args) -> int:
    target = requested_backend(getattr(args, "backend", None))
    resolved = resolve_backend(getattr(args, "backend", None))
    if resolved != "native":
        print("models 子命令读取的是 Gemini 桌面应用的模型列表，需要 native 后端（当前解析为 web）。")
        print("可用 --backend native 强制；web 后端的 --model 为实验性最佳努力，不提供列表。")
        return 0
    try:
        from gd_native import NativeGemini
    except Exception as exc:  # noqa: BLE001
        eprint(f"原生后端模块不可用：{exc}")
        return 11
    gem = NativeGemini(log=lambda m: print("  " + m))
    try:
        gem.connect(launch=True, timeout=45.0)
    except Exception as exc:  # noqa: BLE001
        eprint(f"Gemini 桌面应用不可用：{exc}")
        return 11
    try:
        info = gem.list_models()
    except Exception as exc:  # noqa: BLE001
        eprint(f"读取模型列表失败：{exc}")
        return 11
    models = info.get("models") or []
    print(f"当前模型 : {info.get('current') or '-'}")
    if models:
        print("可选模型 : " + " / ".join(models))
    else:
        print("可选模型 : （未能展开模式选择器：请确认 Gemini 应用已打开、桌面已解锁且窗口未被最小化遮挡，然后重试）")
    print("别名     : auto/自动/默认 · helium/日常 · neon/深入 · carbon/代码   （派发时用 --model 指定，如 --model Neon）")
    _ = target
    return 0


def cmd_run(args) -> int:
    from gd_web import ConvNotFound, NotLoggedIn, PageNotReady, ReplyTimeout, SendFailed, WebError

    project_dir = Path(args.dir).expanduser()
    if not project_dir.is_dir():
        eprint(f"错误：项目目录不存在：{project_dir}")
        return 2
    project_dir = project_dir.resolve()

    brief_path = Path(args.brief).expanduser()
    if not brief_path.is_file():
        eprint(f"错误：任务书文件不存在：{brief_path}")
        return 2
    brief_text = brief_path.read_text(encoding="utf-8-sig", errors="replace").strip()
    if not brief_text:
        eprint(f"错误：任务书为空：{brief_path}")
        return 2

    timeout_min = float(args.timeout) if args.timeout else DEFAULT_TIMEOUT_MIN
    if not math.isfinite(timeout_min) or timeout_min <= 0:
        eprint("错误：--timeout 必须是大于 0 的有限数字（单位：分钟）")
        return 2
    poll_sec_arg = float(args.poll) if args.poll is not None else DEFAULT_POLL_SEC
    if not math.isfinite(poll_sec_arg) or poll_sec_arg <= 0:
        eprint("错误：--poll 必须是大于 0 的有限数字（单位：秒）")
        return 2
    timeout_sec = timeout_min * 60.0
    attach = split_attachments(args.attach)
    for p in attach:
        if not os.path.isfile(p):
            eprint(f"错误：附件不存在：{p}")
            return 2

    conv_id = (args.conv_id or "").strip()
    kind = "followup" if conv_id else "dispatch"

    backend = resolve_backend(getattr(args, "backend", None))
    native_task = False
    native_mount = ""
    if backend == "native":
        native_mount = _mount_for_dir(project_dir)
        want_mode = (getattr(args, "native_mode", None) or os.environ.get("GEMINIDOCK_NATIVE_MODE") or "auto").strip().lower()
        if want_mode not in ("auto", "task", "chat"):
            want_mode = "auto"
        if want_mode == "task" and not native_mount:
            mounted = []
            with contextlib.suppress(Exception):
                from gd_native import connected_folders_info

                for acc in connected_folders_info().get("accounts", []):
                    mounted.extend(acc.get("mounted") or [])
            eprint("错误：--native-mode task 要求 --dir 位于 Gemini 应用已连接的文件夹内；当前已连接：" + ("、".join(mounted) or "无（请先在应用任务模式里连接文件夹，或运行：geminidock connect-folder --dir <目录>）"))
            return 2
        native_task = (want_mode == "task") or (want_mode == "auto" and bool(native_mount))

    ensure_state_dirs()
    # MAYBE_SENT 跨调用防重派：同目录上次发送未确认且尚未处理时，拒绝再次派发（避免同一任务被发进多个对话）
    pending_ms = load_maybe_sent(project_dir)
    if pending_ms:
        pms_tid = str(pending_ms.get("task_id") or "")
        pms_meta = read_json(TASKS_DIR / f"{pms_tid}.json") if pms_tid else {}
        if pms_meta.get("status") == "completed":
            clear_maybe_sent(project_dir)
        else:
            age = fmt_duration(time.time() - float(pending_ms.get("created_at") or time.time()))
            eprint(f"错误（退出码 14 · MAYBE_SENT 防重派）：目录 {project_dir} 上一次发送未确认（任务 {pms_tid or '未知'}，{age}前）。")
            eprint("  请先检查 Gemini 应用当前对话确认是否已收到该任务；确认已处理或确认未发送后，执行：")
            eprint(f"    python geminidock.py dismiss-maybe-sent --dir \"{project_dir}\"")
            eprint("  清除拦截后再重新派发（原任务可用 status / --conv-id 查看）。")
            return 14
    task_id, task_dir = create_task_dir(project_dir)
    (task_dir / "brief.md").write_text(brief_text + "\n", encoding="utf-8")
    if backend == "native" and native_task:
        # 任务模式 + 已连接文件夹：Gemini 自己读 .gemini-task/<id>/brief.md 并写 result.md（与 macOS 原版一致）
        if kind == "followup":
            origin_tid = conv_id[len("app-"):] if conv_id.startswith("app-") else ""
            prompt_inplace = build_task_followup_prompt(project_dir, native_mount, task_id, origin_tid, inplace=True) + f"（任务 ID：{task_id}）"
            prompt = build_task_followup_prompt(project_dir, native_mount, task_id, origin_tid) + f"（任务 ID：{task_id}）"
        else:
            prompt = build_task_prompt(project_dir, native_mount, task_id) + f"（任务 ID：{task_id}）"
            prompt_inplace = ""
    else:
        prompt_inplace = ""
        prompt = (
            build_followup_prompt(project_dir, task_id, conv_id, brief_text, attach)
            if kind == "followup"
            else build_dispatch_prompt(project_dir, task_id, brief_text, attach)
        )
    (task_dir / "prompt.md").write_text(prompt, encoding="utf-8")
    if backend == "web":
        with contextlib.suppress(Exception):
            import gd_quality as gq

            if gq.should_enable_quality_gate(args, task_dir / "brief.md"):
                log_line(f"[{task_id}] [提示] --quality-gate 交回自检目前只支持 native 桌面应用后端，web 后端已忽略")
    result_path = task_dir / "result.md"
    meta_path = TASKS_DIR / f"{task_id}.json"

    started = time.time()
    meta = {
        "task_id": task_id,
        "kind": kind,
        "dir": str(project_dir),
        "task_dir": str(task_dir),
        "brief_path": str(task_dir / "brief.md"),
        "result_path": str(result_path),
        "conv_id": conv_id,
        "conv_title": (getattr(args, "conv_title", None) or "").strip(),
        "line": (getattr(args, "line", None) or "").strip(),
        "app_tag": (getattr(args, "app_tag", None) or "").strip(),
        "model": (args.model or "").strip(),
        "pid": os.getpid(),
        "status": "queued",
        "queued_at": started,
        "started_ts": started,
        "timeout_min": timeout_min,
        "exit_code": None,
        "error": "",
    }
    save_json(meta_path, meta)

    def update(**kw) -> None:
        meta.update(kw)
        with contextlib.suppress(OSError):
            save_json(meta_path, meta)

    mode_label = ""
    if backend == "native":
        mode_label = " · 任务模式+文件夹" if native_task else " · 对话模式"
    log_line(f"[{task_id}] {kind} 开始 · 目录 {project_dir} · 后端 {backend}{mode_label}" + (f" · 续聊 {conv_id}" if conv_id else ""))
    rc = 0
    try:
        with dispatch_lock(task_id, timeout_sec + 120, log=log_line):
            update(status="dispatching", dispatched_at=time.time(), backend=backend)
            if backend == "native":
                res = _run_native(
                    task_id, prompt, attach, conv_id, timeout_sec, args, update, log_line,
                    result_path=result_path, native_task=native_task, native_mount=native_mount,
                    inplace_prompt=prompt_inplace,
                )
            else:
                res = _run_web(task_id, prompt, attach, conv_id, timeout_sec, args, update, log_line)
            reply = (res.get("text") or "").strip()
            if not reply:
                raise SendFailed("Gemini 返回了空回答")
            # 落盘：正文 + 末行 DONE（与原版 result.md 契约一致）。
            # native 任务模式下 result.md 由 Gemini 自己写出（含 DONE），不再重写。
            if not res.get("already_written"):
                result_path.write_text(reply + "\n\nDONE\n", encoding="utf-8")
            elapsed = time.time() - started
            final_conv = (res.get("conv_id") or "").strip()
            if not final_conv:
                # 网页新版前端 / 原生应用均没有 URL 会话 ID：给本机会话句柄，供 followup 校验后续聊
                final_conv = f"local-{task_id}" if backend == "web" else f"app-{task_id}"
            update(
                status="completed",
                conv_id=final_conv,
                ui=res.get("ui") or "",
                elapsed_sec=round(elapsed, 1),
                exit_code=0,
                finished_ts=time.time(),
            )
            if res.get("model_note"):
                update(model_note=res["model_note"])
            if res.get("model_label"):
                update(model_label=res["model_label"], model_tier=res["model_label"], model_readable=True)
            if res.get("conv_title"):
                update(conv_title=res["conv_title"])
            log_line(f"[{task_id}] 完成，用时 {fmt_duration(elapsed)}，结果 {len(reply)} 字符 → {result_path}")
            print(str(result_path.resolve()))
            return 0
    except ReplyTimeout as exc:
        # 超时：已生成的部分正文先落盘（不写 DONE），方便用 --conv-id 续聊
        partial = (exc.partial or "").strip()
        if partial:
            with contextlib.suppress(OSError):
                result_path.write_text(partial + "\n", encoding="utf-8")
        update(
            status="timeout",
            conv_id=meta.get("conv_id") or f"local-{task_id}",
            elapsed_sec=round(time.time() - started, 1),
            exit_code=124,
            error=f"等待回答超时（{timeout_min:g} 分钟）" + ("，已保存部分输出" if partial else ""),
            finished_ts=time.time(),
        )
        log_line(f"[{task_id}] {exc}" + (f"；部分结果：{result_path}" if partial else ""))
        eprint(f"提示：回答未写完。可用 --conv-id {meta.get('conv_id') or '<会话ID>'} 继续追问，或调大 --timeout。")
        return 124
    except ConvNotFound as exc:
        rc = 13
        update(status="failed", elapsed_sec=round(time.time() - started, 1), exit_code=rc, error=str(exc), finished_ts=time.time())
        log_line(f"[{task_id}] 失败：{exc}")
    except NotLoggedIn as exc:
        rc = 11
        update(status="failed", elapsed_sec=round(time.time() - started, 1), exit_code=rc, error=str(exc), finished_ts=time.time())
        log_line(f"[{task_id}] 失败：{exc}")
    except (SendFailed, PageNotReady, WebError) as exc:
        rc = int(getattr(exc, "exit_code", 14) or 14)
        update(status="failed", elapsed_sec=round(time.time() - started, 1), exit_code=rc, error=str(exc), finished_ts=time.time())
        if "MAYBE_SENT" in str(exc):
            update(maybe_sent=True)
            mark_maybe_sent(project_dir, task_id, kind, str(meta.get("conv_id") or f"app-{task_id}"), str(exc))
        log_line(f"[{task_id}] 失败：{exc}")
    except TimeoutError as exc:
        rc = 124
        update(status="failed", elapsed_sec=round(time.time() - started, 1), exit_code=rc, error=str(exc), finished_ts=time.time())
        log_line(f"[{task_id}] {exc}")
    except KeyboardInterrupt:
        rc = 130
        update(status="interrupted", elapsed_sec=round(time.time() - started, 1), exit_code=rc, error="用户中断", finished_ts=time.time())
        log_line(f"[{task_id}] 被中断")
    except Exception as exc:  # noqa: BLE001
        rc = 14
        update(status="failed", elapsed_sec=round(time.time() - started, 1), exit_code=rc, error=f"未预期异常：{exc}", finished_ts=time.time())
        log_line(f"[{task_id}] 未预期异常：{exc!r}")
    return rc


def _task_records() -> list[dict]:
    records = []
    if not TASKS_DIR.is_dir():
        return records
    for path in TASKS_DIR.glob("*.json"):
        st = read_json(path)
        if st:
            st.setdefault("task_id", path.stem)
            st["_mtime"] = _safe_mtime(path)
            records.append(st)
    records.sort(key=lambda s: s.get("_mtime", 0), reverse=True)
    return records


def cmd_status(args) -> int:
    records = _task_records()
    running: list[dict] = []
    recent: list[dict] = []
    now = time.time()
    for st in records:
        status = st.get("status", "unknown")
        if status in ("queued", "dispatching", "running"):
            if not pid_alive(int(st.get("pid") or 0)):
                st["status"] = "exited"
                st["error"] = st.get("error") or "进程已异常退出"
                with contextlib.suppress(OSError):
                    clean = {k: v for k, v in st.items() if not k.startswith("_")}
                    save_json(TASKS_DIR / f"{st['task_id']}.json", clean)
                recent.append(st)
            else:
                running.append(st)
        else:
            recent.append(st)

    if getattr(args, "json", False):
        out = {
            "running": [{k: v for k, v in s.items() if k != "_mtime"} for s in running],
            "recent": [{k: v for k, v in s.items() if k != "_mtime"} for s in (recent if args.all else recent[:10])],
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if running:
        print(f"正在运行的任务（{len(running)} 个）：")
        for st in running:
            elapsed = fmt_duration(now - float(st.get("dispatched_at") or st.get("started_ts") or now))
            done_flag, detail = check_result_done(Path(st.get("result_path") or "")) if st.get("result_path") else (False, "")
            print(f"  - [{st.get('task_id')}] PID={st.get('pid')} 状态={st.get('status')} 已跑={elapsed} 超时={st.get('timeout_min')}分钟")
            print(f"    目录: {st.get('dir')}  会话: {st.get('conv_id') or '-'}")
            print(f"    结果: {st.get('result_path')} ({'已完成' if done_flag else detail})")
    else:
        print("当前没有正在运行的任务。")

    shown = recent if args.all else recent[:5]
    if shown:
        print(f"\n最近任务记录（显示 {len(shown)} / {len(recent)} 条）：")
        for st in shown:
            dur = fmt_duration(st["elapsed_sec"]) if st.get("elapsed_sec") is not None else "-"
            extra = f" 原因={st['error']}" if st.get("error") else ""
            cid = f" 会话={st['conv_id']}" if st.get("conv_id") else ""
            print(f"  - [{st.get('task_id')}] 状态={st.get('status')} 耗时={dur} 目录={st.get('dir')}{cid}{extra}")
    return 0


def _check_native_section(target: str):
    """打印原生应用后端状态。返回 True（可用）/ False（不可用）/ None（未安装且非强制 native）。"""
    try:
        from gd_native import NativeGemini, account_alias, app_exe, app_version, connected_folders_info, find_main_window
    except Exception as exc:
        print(f"  [X] 原生后端模块加载失败：{exc}")
        return False
    exe = app_exe()
    if not exe:
        print("  原生应用     : 未安装（%LOCALAPPDATA%\\Google\\Gemini 下没有 app-*\\Gemini.exe）")
        return False if target == "native" else None
    running = find_main_window() is not None
    print(f"  原生应用     : {exe}  v{app_version()}（{'运行中' if running else '未运行'}）")
    if target == "web":
        return None
    gem = NativeGemini(log=lambda m: print("      " + m))
    try:
        gem.connect(launch=True, timeout=45.0)
    except Exception as exc:
        print(f"  [X] 原生后端不可用：{exc}")
        return False
    cur_model = ""
    with gem._temporarily_visible():
        st = gem.snapshot()
        try:
            cur_model = gem.current_model()
        except Exception:
            cur_model = ""
    title = st.get("title") or "-"
    print(f"  [√] 原生后端就绪：UIA 已附着 Gemini 应用（页面标题：{title}）")
    if cur_model:
        print(f"      当前模型：{cur_model}（--model 可切换：自动 / Helium / Neon / Carbon）")
    if st.get("stop"):
        print("      [注意] 应用当前正在生成回答")
    elif not st.get("blank"):
        print("      [注意] 输入框里有未发送草稿（派发前会中止以保护草稿）")
    alias = account_alias()
    folders = connected_folders_info()
    accs = folders.get("accounts") or []
    if accs:
        for acc in accs:
            who = acc.get("alias") or alias or "默认账号"
            print(f"      已连接文件夹（{who}）：{', '.join(acc.get('mounted') or []) or '无'}；绑定会话 {len(acc.get('chats') or [])} 个")
    else:
        print("      应用内尚未连接本地文件夹（native 将用对话模式；在应用任务模式里连接文件夹后可走「任务模式+文件夹」）")
    return True


def _check_web(_args) -> int:
    import gd_cdp

    print(f"  浏览器配置   : {PROFILE_DIR}")
    print(f"  调试端口     : {DEBUG_PORT}（{'存活' if gd_cdp.browser_version(DEBUG_PORT) else '未启动'}）")
    browser = gd_cdp.find_browser()
    if not browser:
        print("  [X] 未找到 Chrome / Edge，请安装 Chrome 或设置 GEMINIDOCK_BROWSER")
        return 11
    print(f"  浏览器       : {browser}")
    print(f"  站点         : {BASE_URL}（{'无头' if HEADLESS else '有头'}模式）")
    try:
        cdp, web, launched = open_web(f"{BASE_URL}/")
    except Exception as exc:
        print(f"  [X] 无法连接浏览器：{exc}")
        return 11
    try:
        web.navigate(f"{BASE_URL}/app")
        try:
            st = web._wait_document(30.0, ("ok",), "检查登录态")
        except NotLoggedIn as exc:
            print(f"  [X] {exc}")
            return 11
        except Exception as exc:
            print(f"  [X] 页面状态异常：{exc}")
            return 11
        ui = st.get("ui") or "unknown"
        if st.get("guest"):
            print(f"  [√] Gemini 网页可用：访客模式（未登录），输入框正常（页面前端：{ui}）")
            print("      访客模式适合临时自检；登录后会话更完整（geminidock login --backend web）。")
        else:
            print(f"  [√] 已登录，Gemini 输入框可用（页面前端：{ui}）")
            print("  网页后端就绪。" + ("（本次新启动了后台浏览器）" if launched else ""))
        return 0
    finally:
        with contextlib.suppress(Exception):
            cdp.close()


def cmd_check(args) -> int:
    import gd_cdp

    target = requested_backend(getattr(args, "backend", None))
    resolved = resolve_backend(getattr(args, "backend", None))
    print(f"GeminiDock-Win {VERSION}")
    print(f"  Python       : {sys.version.split()[0]} ({sys.executable})")
    print(f"  状态目录     : {STATE_DIR}")
    print(f"  默认后端     : {resolved}（--backend native|web 可强制切换）")

    if args.close:
        ok = gd_cdp.close_browser(DEBUG_PORT)
        print("  已关闭后台浏览器" if ok else "  关闭失败（可手动结束 chrome 进程）")
        return 0 if ok else 11

    native_rc = None
    if target != "web":
        print("--- 原生应用后端（Gemini.exe / UI Automation）---")
        native_rc = _check_native_section(target)
    web_rc = None
    if target != "native":
        print("--- 网页后端（Chrome DevTools Protocol）---")
        web_rc = _check_web(args)

    if target == "native":
        return 0 if native_rc else 11
    if target == "web":
        return web_rc
    return 0 if (native_rc or web_rc == 0) else 11


def cmd_login(args) -> int:
    import gd_cdp

    target = requested_backend(getattr(args, "backend", None))
    if target in ("native", "auto"):
        try:
            from gd_native import NativeGemini, app_exe
        except Exception as exc:  # noqa: BLE001
            eprint(f"原生后端模块不可用：{exc}")
            return 11
        if app_exe():
            print("原生后端：登录就在 Gemini 桌面应用窗口里完成（与浏览器无关）。")
            gem = NativeGemini(log=lambda m: print("  " + m))
            try:
                gem.connect(launch=True, timeout=45.0)
                print("已检测到 Gemini 应用已登录且输入框可用，无需额外操作。")
                return 0
            except NotLoggedIn as exc:
                print(str(exc))
            except Exception as exc:  # noqa: BLE001
                print(f"当前状态：{exc}")
            print("请在弹出的 Gemini 应用窗口里完成 Google 账号登录，检测到输入框后会自动继续（Ctrl+C 取消）…")
            deadline = time.monotonic() + (600 if sys.stdin and sys.stdin.isatty() else 120)
            try:
                while time.monotonic() < deadline:
                    time.sleep(2.0)
                    try:
                        g2 = NativeGemini()
                        g2.connect(launch=False, timeout=3.0)
                        print("登录成功！Gemini 应用输入框已可用，后续派发会直接复用。")
                        return 0
                    except Exception:
                        continue
            except KeyboardInterrupt:
                eprint("已取消")
                return 130
            eprint("未检测到已登录的 Gemini 应用。可重跑 geminidock login --backend native。")
            return 11
        if target == "native":
            eprint("未安装 Gemini 桌面应用，无法进行 native 登录。")
            return 11
        # auto 且未安装应用 → 走网页后端登录

    if not gd_cdp.find_browser():
        eprint("未找到 Chrome / Edge，请先安装 Chrome 或设置 GEMINIDOCK_BROWSER")
        return 11
    # 登录必须可见：先关掉无头实例，再用有头模式打开登录页
    if gd_cdp.browser_version(DEBUG_PORT):
        gd_cdp.close_browser(DEBUG_PORT)
        time.sleep(0.5)
    try:
        gd_cdp.ensure_browser(DEBUG_PORT, PROFILE_DIR, headless=False, start_url=f"{BASE_URL}/app")
    except Exception as exc:
        eprint(f"启动浏览器失败：{exc}")
        return 11
    print("已打开独立的 Gemini 浏览器窗口（配置目录与日常 Chrome 隔离）。")
    print("请在该窗口里用你的 Google 账号登录 Gemini，登录成功并能看到输入框即可。")
    try:
        cdp = gd_cdp.attach_page(DEBUG_PORT, f"{BASE_URL}/", create_url=f"{BASE_URL}/app")
        from gd_web import GeminiWeb

        web = GeminiWeb(cdp)
        web.navigate(f"{BASE_URL}/app")
    except Exception as exc:
        eprint(f"无法附着登录页面：{exc}")
        return 11

    ok = False
    try:
        if sys.stdin and sys.stdin.isatty():
            try:
                input("登录完成后按回车继续（Ctrl+C 放弃）…")
            except (EOFError, OSError):
                pass
            with contextlib.suppress(Exception):
                web.navigate(f"{BASE_URL}/app")
        # 无论是否等了回车，都给最多 90 秒等待登录态生效（账号头像出现、"登录"按钮消失）
        verify_deadline = time.monotonic() + 90
        while time.monotonic() < verify_deadline:
            st = web.state()
            if st.get("account") == "ok" and not st.get("guest"):
                ok = True
                break
            time.sleep(1.0)
        if not ok and sys.stdin and sys.stdin.isatty():
            eprint("未检测到已登录状态（页面仍显示“登录”入口）。确认登录完成后再按回车重试，或直接重跑 geminidock login。")
    except KeyboardInterrupt:
        eprint("已取消")
        return 130
    finally:
        with contextlib.suppress(Exception):
            cdp.close()
        gd_cdp.close_browser(DEBUG_PORT)

    if ok:
        print("登录成功！凭证已保存在独立配置目录，后续派发会在后台复用。")
        return 0
    eprint("登录未完成。可重新运行 geminidock login 再试。")
    return 11


def _find_task_by_conv(conv_id: str) -> dict:
    """按 conv_id（app-<tid>、local-<tid>、task_id 或裸 tid）查找任务元数据。"""
    cid = (conv_id or "").strip()
    if not cid:
        return {}
    for meta in _task_records():
        tid = str(meta.get("task_id") or "")
        known = {str(meta.get("conv_id") or ""), tid, f"app-{tid}", f"local-{tid}"}
        if cid in known:
            return meta
    return {}


def cmd_resolve_mount(args) -> int:
    if not args.dir:
        eprint("错误：resolve-mount 必须指定 --dir <项目文件夹>")
        return 2
    try:
        from gd_native import resolve_mount

        data = resolve_mount(args.dir)
    except Exception as exc:  # noqa: BLE001
        eprint(f"解析失败：{exc}")
        return 11
    if getattr(args, "json", False):
        print(json.dumps(data, ensure_ascii=False))
        return 0
    active = data.get("active_user_alias")
    if active:
        print(f"当前账号: {active}")
    print(f"目标目录: {data.get('target_dir')}")
    print(f"匹配方式: {data.get('folder_mode')}")
    print(f"挂载目录: {data.get('mount_dir') or '（无，需先在 Gemini 应用任务模式里连接父目录）'}")
    return 0


def cmd_setup_roots(args) -> int:
    try:
        from gd_native import connected_mounts, resolve_mount
    except Exception as exc:  # noqa: BLE001
        eprint(f"原生挂载模块不可用：{exc}")
        return 11
    roots = list(getattr(args, "roots", None) or [])
    if not roots:
        mounts = connected_mounts()
        if not mounts:
            eprint("[geminidock] 当前账号没有已连接文件夹；请在 Gemini 应用任务模式里连接父目录。")
            return 13
        for m in mounts:
            print(f"[geminidock] 已连接父目录：{m}")
        print("说明：Windows 版不会自动弹出系统文件夹选择框；新增目录请在 Gemini 应用 → 任务模式 → 文件夹 → 添加新文件夹 中完成。")
        return 0
    failed = 0
    for raw in roots:
        target = Path(raw).expanduser()
        if not target.exists() or not target.is_dir():
            eprint(f"[geminidock] 跳过不存在的目录：{target}")
            continue
        data = resolve_mount(str(target))
        mode = data.get("folder_mode")
        if mode in ("exact", "parent"):
            print(f"[geminidock] 父目录就绪：{target} (mode={mode}, mount={data.get('mount_dir')})")
        else:
            eprint(f"[geminidock] 目录未连接：{target}（请在 Gemini 应用任务模式里连接该目录或其父目录）")
            failed += 1
    return 0 if failed == 0 else 13


def cmd_connect_folder(args) -> int:
    if not args.dir:
        eprint("错误：connect-folder 必须指定 --dir <父目录>")
        return 2
    target = Path(args.dir).expanduser()
    if not target.exists() or not target.is_dir():
        eprint(f"错误：目录不存在或不是文件夹：{target}")
        return 2
    try:
        from gd_native import resolve_mount

        data = resolve_mount(str(target))
    except Exception as exc:  # noqa: BLE001
        eprint(f"解析失败：{exc}")
        return 11
    mode = data.get("folder_mode")
    if mode == "exact":
        print(f"[geminidock] 目录已连接：{target} (mode=exact, mount={data.get('mount_dir')})")
        return 0
    if mode == "parent":
        print(f"[geminidock] 目标已被已连接父目录覆盖：{target} (mode=parent, mount={data.get('mount_dir')})")
        return 0
    backend = resolve_backend(getattr(args, "backend", None))
    auto_err = ""
    if backend == "native":
        try:
            from gd_native import NativeGemini, native_installed

            if not native_installed():
                raise RuntimeError("未检测到 Gemini 桌面应用（Gemini.exe）")
            print(f"[geminidock] 自动打开 Gemini 应用的文件夹选择器并连接：{target} …")
            gem = NativeGemini(log=lambda m: eprint(f"[connect-folder] {m}"))
            gem.connect(launch=True, timeout=45.0)
            gem.connect_folder_ui(
                str(target),
                timeout=90.0,
                log=lambda m: print(f"[connect-folder] {m}"),
            )
            try:
                data2 = resolve_mount(str(target))
            except Exception:
                data2 = {}
            print(
                f"[geminidock] 目录已连接：{target} "
                f"(mode={data2.get('folder_mode') or 'exact'}, mount={data2.get('mount_dir') or target})"
            )
            return 0
        except Exception as exc:  # noqa: BLE001
            auto_err = str(exc)
            eprint(f"[geminidock] 自动连接未成功：{auto_err}")
            eprint("[geminidock] 已回退为手动授权指引：")
    else:
        eprint("[geminidock] 该目录尚未连接。请手动完成一次授权：")
    eprint("  1) 打开 Gemini 桌面应用 → 任务模式 → 点击输入区「文件夹」→「添加新文件夹」")
    eprint(f"  2) 选择目录：{target.resolve()}")
    eprint("  3) 重新运行：geminidock check 或 geminidock resolve-mount --dir <目录>")
    return 13


def cmd_read_model(args) -> int:
    resolved = resolve_backend(getattr(args, "backend", None))
    if resolved != "native":
        info = {"model_readable": False, "model_tier": "", "message": "web 后端不支持读取模型档位（仅 native 桌面应用支持）"}
        print(json.dumps(info, ensure_ascii=False))
        return 1
    try:
        from gd_native import NativeGemini
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"model_readable": False, "model_tier": "", "message": f"原生后端不可用：{exc}"}, ensure_ascii=False))
        return 1
    gem = NativeGemini(log=lambda m: None)
    try:
        gem.connect(launch=True, timeout=45.0)
        with gem._temporarily_visible():
            tier = gem.current_model()
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"model_readable": False, "model_tier": "", "message": f"读取当前模型失败：{exc}"}, ensure_ascii=False))
        return 1
    if tier:
        print(json.dumps({"model_readable": True, "model_tier": tier, "message": ""}, ensure_ascii=False))
        return 0
    print(json.dumps({"model_readable": False, "model_tier": "", "message": "未能从界面读到当前模型"}, ensure_ascii=False))
    return 1


def cmd_dump(args) -> int:
    payload: dict = {
        "version": VERSION,
        "state_dir": str(STATE_DIR),
        "backend": resolve_backend(getattr(args, "backend", None)),
        "tasks_dir": str(TASKS_DIR),
        "recent_tasks": [],
        "running_tasks": [],
    }
    for meta in _task_records()[:10]:
        row = {k: meta.get(k) for k in ("task_id", "kind", "status", "conv_id", "dir", "result_path", "exit_code", "elapsed_sec", "error")}
        payload["recent_tasks"].append(row)
        if meta.get("status") in ("queued", "dispatching", "running"):
            payload["running_tasks"].append(meta.get("task_id"))
    try:
        from gd_native import (
            account_alias,
            app_exe,
            app_version,
            connected_mounts,
            find_main_window,
            native_installed,
        )

        payload["native"] = {
            "installed": native_installed(),
            "exe": str(app_exe()) if app_exe() else "",
            "version": app_version(),
            "window_found": find_main_window() is not None,
            "account_alias": account_alias(),
            "connected_mounts": connected_mounts(),
        }
    except Exception as exc:  # noqa: BLE001
        payload["native"] = {"error": str(exc)}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def cmd_dismiss_backup_prompt(args) -> int:
    _ = args
    print(json.dumps({"ok": True, "backup_skipped": False, "message": "Windows 版 Gemini 应用无备份上限提示卡片，无需处理"}, ensure_ascii=False))
    return 0


def cmd_conv_health(args) -> int:
    cid = (getattr(args, "conv_id", None) or "").strip()
    if not cid:
        eprint("错误：conv-health 需要 --conv-id <会话ID>")
        return 2
    meta = _find_task_by_conv(cid)
    if not meta:
        data = {"ok": False, "code": 18, "conv_id": cid, "message": "未找到对应会话/任务记录，无法追问，请改用新派", "status": {}}
        healthy, code = False, 18
    else:
        st = str(meta.get("status") or "")
        if st == "completed":
            healthy, code, msg = True, 0, "ok"
        elif st in ("queued", "dispatching", "running"):
            healthy, code, msg = False, 18, "原会话仍在运行中，无法追问，请改用新派"
        else:
            healthy, code, msg = False, 18, f"原会话不健康（上次状态：{st or 'unknown'}），建议改用新派"
        status = {k: meta.get(k) for k in ("task_id", "kind", "status", "conv_id", "dir", "result_path", "elapsed_sec", "exit_code", "error", "model_label") if k in meta}
        data = {"ok": healthy, "code": code, "conv_id": cid, "message": msg, "status": status}
    if getattr(args, "json", False):
        print(json.dumps(data, ensure_ascii=False))
    elif not healthy:
        eprint(f"错误：{data['message']}")
    else:
        print("ok")
    return 0 if healthy else code


def cmd_conv_activity(args) -> int:
    cid = (getattr(args, "conv_id", None) or "").strip()
    if not cid:
        eprint("错误：conv-activity 需要 --conv-id <会话ID>")
        return 2
    meta = _find_task_by_conv(cid)
    if not meta:
        print(json.dumps({"ok": False, "conv_found": False, "conv_id": cid, "message": "未找到对应会话/任务记录"}, ensure_ascii=False))
        return 1
    st = str(meta.get("status") or "")
    elapsed = meta.get("elapsed_sec")
    if elapsed is None and meta.get("started_ts"):
        elapsed = round(time.time() - float(meta["started_ts"]), 1)
    data = {
        "ok": True,
        "conv_found": True,
        "conv_id": cid,
        "task_id": meta.get("task_id"),
        "status": st,
        "in_progress": st in ("queued", "dispatching", "running"),
        "needs_attention": False,
        "elapsed_sec": elapsed,
        "result_path": meta.get("result_path") or "",
        "exit_code": meta.get("exit_code"),
        "error": meta.get("error") or "",
    }
    print(json.dumps(data, ensure_ascii=False))
    return 0


def cmd_rename_conv(args) -> int:
    cid = (getattr(args, "conv_id", None) or "").strip()
    title = ((getattr(args, "title", None) or getattr(args, "conv_title", None) or "")).strip()[:28]
    if not cid or not title:
        eprint("错误：rename-conv 需要 --conv-id 和 --title")
        return 2
    meta = _find_task_by_conv(cid)
    if not meta:
        print(json.dumps({"ok": False, "error": f"未找到会话 {cid} 对应的任务记录"}, ensure_ascii=False))
        return 14
    old_title = str(meta.get("conv_title") or "").strip()
    records = _task_records()
    is_latest = bool(records) and str(records[0].get("task_id") or "") == str(meta.get("task_id") or "")
    if not old_title and not is_latest:
        print(json.dumps({"ok": False, "error": "任务记录里没有原标题且该任务不是最近一条，无法在侧栏定位会话；下次派发请用 --conv-title 记录标题", "conv_id": cid}, ensure_ascii=False))
        return 14
    try:
        from gd_native import NativeGemini

        gem = NativeGemini(log=lambda m: None)
        gem.connect(launch=True, timeout=45.0)
        actual = gem.rename_conversation(title, old_title=old_title)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc), "conv_id": cid}, ensure_ascii=False))
        return 14
    meta_path = TASKS_DIR / f"{meta.get('task_id')}.json"
    with contextlib.suppress(OSError):
        fresh = read_json(meta_path) or {}
        fresh["conv_title"] = actual
        save_json(meta_path, fresh)
    print(json.dumps({"ok": True, "conv_id": cid, "title": actual, "conv_title": actual}, ensure_ascii=False))
    return 0


def cmd_pool_status(args) -> int:
    _ = args
    print("当前没有会话复用池记录（Windows 版为单窗口模型：任务模式每次派发/追问自动新建对话并附加文件夹，不维护持久复用槽位）。")
    return 0


def cmd_pool_free(args) -> int:
    if not args.dir:
        eprint("错误：pool-free 必须指定 --dir <项目文件夹>")
        return 2
    try:
        from gd_native import resolve_mount

        data = resolve_mount(args.dir)
    except Exception as exc:  # noqa: BLE001
        eprint(f"解析失败：{exc}")
        return 11
    mounted = data.get("folder_mode") in ("exact", "parent") and bool(data.get("mount_dir"))
    running = [
        m for m in _task_records()
        if m.get("status") in ("queued", "dispatching", "running") and pid_alive(int(m.get("pid") or 0))
    ]
    if not mounted:
        payload = {
            "ok": False, "free_count": 0, "busy_count": 0, "reserved_count": 0, "unusable_count": 0,
            "total_for_mount": 0,
            "folder_mode": data.get("folder_mode", "unconnected"), "mount_dir": "",
            "target_dir": data.get("target_dir", ""), "free_conv_ids": [],
        }
        print(json.dumps(payload, ensure_ascii=False) if getattr(args, "json", False) else f"idle=0 busy=0 reserved=0 unusable=0 total=0 mount=(未连接) target={payload['target_dir']}")
        return 1
    busy = 1 if running else 0
    free = 0 if running else 1
    payload = {
        "ok": bool(free), "free_count": free, "busy_count": busy, "reserved_count": 0, "unusable_count": 0,
        "total_for_mount": 1,
        "folder_mode": data.get("folder_mode"), "mount_dir": data.get("mount_dir", ""),
        "target_dir": data.get("target_dir", ""), "free_conv_ids": ["single-slot"] if free else [],
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"idle={free} busy={busy} reserved=0 unusable=0 total=1 mount={payload['mount_dir']}")
    return 0 if free else 1


def cmd_prepare_pool(args) -> int:
    if not args.dir:
        eprint("错误：prepare-pool 必须指定 --dir <父目录>")
        return 2
    target = Path(args.dir).expanduser()
    if not target.exists() or not target.is_dir():
        eprint(f"错误：目录不存在或不是文件夹：{target}")
        return 2
    try:
        from gd_native import resolve_mount

        data = resolve_mount(str(target))
    except Exception as exc:  # noqa: BLE001
        eprint(f"解析失败：{exc}")
        return 11
    mode = data.get("folder_mode")
    if mode in ("exact", "parent"):
        print(
            f"[geminidock] 目录已连接（mount={data.get('mount_dir')}, mode={mode}）。"
            "Windows 版任务模式每次派发/追问会自动新建对话并附加文件夹，无需预建复用槽位（--count 忽略）。"
        )
        return 0
    eprint(f"[geminidock] 目录未连接：{target}；请先在 Gemini 应用任务模式里连接该目录或其父目录。")
    return 13


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="geminidock",
        description="Windows 版 GeminiDock：通过 UI Automation 驱动本机 Gemini 桌面应用（或 Chrome 驱动网页版），把 Gemini 变成后台子代理（CLI + MCP）",
    )
    p.add_argument("command", nargs="?", help=(
        "子命令：login / check / status / close / version / models / resolve-mount / setup-roots / "
        "connect-folder / read-model / dump / conv-health / conv-activity / pool-status / pool-free / "
        "prepare-pool / dismiss-backup-prompt / dismiss-maybe-sent（省略则为派发任务）"
    ))
    p.add_argument("roots", nargs="*", help="配合 setup-roots 使用：要检查/准备的父目录列表（省略则检查已连接目录）")
    p.add_argument("--dir", help="项目文件夹路径（派发/追问的目标目录）")
    p.add_argument("--brief", help="任务书文件路径（追问时即追问内容文件）")
    p.add_argument("--conv-id", help="已有会话 ID：在该对话中追问续做")
    p.add_argument("--backend", help="后端：native（Gemini.exe 桌面应用 + UI Automation）或 web（Chrome 驱动 gemini.google.com）；默认 auto（装了桌面应用就优先 native）")
    p.add_argument("--native-mode", choices=["auto", "task", "chat"], help="native 后端模式：task=任务模式+已连接文件夹（Gemini 自己读写项目文件）；chat=普通对话；auto=--dir 位于已连接文件夹内时用 task，否则 chat")
    p.add_argument("--model", help="指定模型：native 支持 自动/Helium/Neon/Carbon（或其别名 auto/helium/neon/carbon，如 --model Neon）；web 为实验性最佳努力；也可用 models 子命令查看可选列表")
    p.add_argument("--attach", action="append", help="随消息上传的附件路径，可重复或用分号分隔")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_MIN, help="等待回答的总超时（分钟，默认 15）")
    p.add_argument("--poll", type=float, default=DEFAULT_POLL_SEC, help="轮询间隔秒数（默认 1）")
    p.add_argument("--conv-title", help="派发/追问完成后把侧栏对话重命名为该标题（≤28 字；同时写入任务元数据）")
    p.add_argument("--title", help="配合 rename-conv 使用：新的侧栏对话标题（≤28 字）")
    p.add_argument("--steer-file", help="中途插话信号文件路径：运行期间写入非空文本即可停止当前生成并发送新指令（消费后删除该文件）")
    p.add_argument("--quality-gate", action="store_true", help="启用交回自检：任务完成后机检 result.md（首行状态 / 五段式章节 / 验收文件 / 验证证据），不达标自动追问最多 2 轮，仍不达标降级为 状态: partial（也可用 GEMINI_APP_QUALITY_GATE=1 或任务书含「状态: ok|partial|blocked」自动启用）")
    p.add_argument("--line", help="记录到任务元数据的线名")
    p.add_argument("--app-tag", help="记录到任务元数据的 4 位短编号")
    p.add_argument("--count", type=int, default=1, help="配合 prepare-pool 使用（Windows 版忽略：无需预建复用槽位）")
    p.add_argument("--allow-folder-menu", action="store_true", help="兼容原版参数（Windows 版忽略）")
    p.add_argument("--allow-open-panel", action="store_true", help="兼容原版参数（Windows 版忽略）")
    p.add_argument("--all", action="store_true", help="配合 status：显示全部历史记录")
    p.add_argument("--json", action="store_true", help="配合 status/resolve-mount/conv-health/pool-free 等：输出 JSON")
    p.add_argument("--close", action="store_true", help="配合 check：检查完关闭后台浏览器")
    return p


def main(argv: list[str] | None = None) -> int:
    if os.environ.get("GEMINIDOCK_DEBUG_STACK"):
        # 排查用：设为 1 打到 stderr，设为文件路径则追加到该文件；每 8 秒 dump 全部线程栈
        import faulthandler

        target = os.environ["GEMINIDOCK_DEBUG_STACK"]
        stream = sys.stderr
        if target not in ("1", "true", "yes"):
            try:
                stream = open(target, "a", encoding="utf-8")
            except OSError:
                stream = sys.stderr
        faulthandler.dump_traceback_later(8, repeat=True, file=stream)
    _reconfigure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    cmd = (args.command or "").lower()
    if cmd in ("version", "-v", "--version"):
        print(f"geminidock {VERSION}")
        return 0
    if cmd in ("login", "auth"):
        return cmd_login(args)
    if cmd in ("check", "doctor"):
        return cmd_check(args)
    if cmd in ("status", "ps"):
        return cmd_status(args)
    if cmd in ("models", "model"):
        return cmd_models(args)
    if cmd in ("read-model",):
        return cmd_read_model(args)
    if cmd in ("resolve-mount",):
        return cmd_resolve_mount(args)
    if cmd in ("setup-roots",):
        return cmd_setup_roots(args)
    if cmd in ("connect-folder",):
        return cmd_connect_folder(args)
    if cmd in ("dump",):
        return cmd_dump(args)
    if cmd in ("dismiss-backup-prompt",):
        return cmd_dismiss_backup_prompt(args)
    if cmd in ("dismiss-maybe-sent",):
        return cmd_dismiss_maybe_sent(args)
    if cmd in ("conv-health",):
        return cmd_conv_health(args)
    if cmd in ("conv-activity",):
        return cmd_conv_activity(args)
    if cmd in ("rename-conv",):
        return cmd_rename_conv(args)
    if cmd == "pool-status":
        return cmd_pool_status(args)
    if cmd == "pool-free":
        return cmd_pool_free(args)
    if cmd in ("prepare-pool",):
        return cmd_prepare_pool(args)
    if cmd in ("close", "quit", "stop"):
        import gd_cdp

        ok = gd_cdp.close_browser(DEBUG_PORT)
        print("已关闭后台浏览器" if ok else "后台浏览器未运行或关闭失败")
        return 0 if ok else 0
    if cmd and cmd not in ("run", "dispatch", "followup"):
        eprint(f"未知子命令：{args.command}")
        parser.print_help(sys.stderr)
        return 2

    if not args.dir or not args.brief:
        eprint("错误：派发任务必须同时指定 --dir <项目文件夹> 与 --brief <任务书文件>；子命令见 geminidock --help（check / login / status / resolve-mount / ...）。")
        parser.print_help(sys.stderr)
        return 2
    return cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())

"""gd_cdp.py — 零第三方依赖的最小 Chrome DevTools Protocol 客户端（纯标准库）。

职责：
  1. 定位本机 Chrome / Edge；
  2. 以固定调试端口 + 独立用户数据目录启动（或复用）无头/有头浏览器；
  3. 提供极简 WebSocket 客户端与同步 CDP 会话（call / eval / 等待加载）。

仅供 GeminiDock-Win 内部使用，不保证对外 API 稳定。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# 浏览器定位与启动
# --------------------------------------------------------------------------- #

_WIN_BROWSER_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]
_POSIX_BROWSER_CANDIDATES = [
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]


def find_browser() -> str | None:
    """按 环境变量 → 常见安装路径 → PATH 的顺序定位 Chromium 系浏览器。"""
    env = os.environ.get("GEMINIDOCK_BROWSER", "").strip().strip('"')
    if env:
        if os.path.isfile(env):
            return env
        found = shutil.which(env)
        if found:
            return found
    candidates = _WIN_BROWSER_CANDIDATES if os.name == "nt" else _POSIX_BROWSER_CANDIDATES
    for cand in candidates:
        if os.path.isfile(cand):
            return cand
    for name in ("google-chrome", "chrome", "chromium", "msedge", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    return None


def default_ua_version(browser_path: str) -> str:
    """从安装目录推断 Chrome 主版本号，用于拼接正常 UA（避免 HeadlessChrome 标识）。"""
    try:
        app_dir = Path(browser_path).resolve().parent
        # <Application>/<version>/chrome.exe  → 取 Application 目录下形如 x.y.z.w 的子目录
        for base in (app_dir.parent, app_dir):
            versions = []
            for child in base.iterdir():
                if child.is_dir():
                    parts = child.name.split(".")
                    if len(parts) >= 3 and all(p.isdigit() for p in parts[:3]):
                        versions.append((tuple(int(p) for p in parts[:3]), child.name))
            if versions:
                versions.sort(reverse=True)
                return versions[0][1]
    except OSError:
        pass
    return "131.0.0.0"


def _normal_ua(browser_path: str) -> str:
    ver = default_ua_version(browser_path)
    if sys.platform == "win32":
        plat = "Windows NT 10.0; Win64; x64"
    elif sys.platform == "darwin":
        plat = "Macintosh; Intel Mac OS X 10_15_7"
    else:
        plat = "X11; Linux x86_64"
    return f"Mozilla/5.0 ({plat}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{ver} Safari/537.36"


# --------------------------------------------------------------------------- #
# HTTP 探测
# --------------------------------------------------------------------------- #


def http_json(port: int, path: str, method: str = "GET", timeout: float = 3.0) -> Any:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw) if raw.strip() else {}


def browser_version(port: int, timeout: float = 1.5) -> dict | None:
    """调试端口存活则返回 /json/version 内容，否则 None。"""
    try:
        return http_json(port, "/json/version", timeout=timeout)
    except Exception:
        return None


def list_pages(port: int, timeout: float = 3.0) -> list[dict]:
    try:
        data = http_json(port, "/json/list", timeout=timeout)
        return [t for t in data if isinstance(t, dict) and t.get("type") == "page"]
    except Exception:
        return []


# --------------------------------------------------------------------------- #
# 启动 / 复用 / 关闭
# --------------------------------------------------------------------------- #


def ensure_browser(
    port: int,
    profile_dir: Path,
    headless: bool = True,
    start_url: str = "about:blank",
    timeout: float = 30.0,
) -> tuple[str, bool]:
    """确保调试端口可用。返回 (浏览器可执行文件路径, 是否本次新启动)。

    浏览器以分离进程启动，CLI 退出后仍常驻（保留登录态、加快下次派发）。
    """
    browser = find_browser()
    if not browser:
        raise BrowserNotFound("未找到 Chrome / Edge，请安装 Chrome 或设置 GEMINIDOCK_BROWSER 指向 chrome.exe")

    if browser_version(port) is not None:
        return browser, False

    profile_dir.mkdir(parents=True, exist_ok=True)
    args: list[str] = [
        browser,
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-popup-blocking",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-features=Translate,TranslateUI,OptimizationHints,MediaRouter,msEdgeTranslate",
        "--disable-sync",
        "--hide-crash-restore-bubble",
        "--window-size=1280,960",
        f"--user-agent={_normal_ua(browser)}",  # 无头模式默认 UA 带 HeadlessChrome，会触发站点兼容提示
    ]
    if headless:
        args.append("--headless=new")
    args.append(start_url)

    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        # 脱离控制台 + 独立进程组：不弹黑框，父进程退出后浏览器常驻
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(args, **kwargs)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if browser_version(port) is not None:
            return browser, True
        time.sleep(0.25)
    raise BrowserStartFailed(f"浏览器调试端口 {port} 在 {timeout:.0f}s 内未就绪（可设置 GEMINIDOCK_HEADFUL=1 排查，或检查 {profile_dir} 是否被其它 Chrome 实例占用）")


def close_browser(port: int, timeout: float = 5.0) -> bool:
    """请求浏览器自己退出（Browser.close），失败则返回 False。"""
    ver = browser_version(port)
    if not ver:
        return True
    ws_url = ver.get("webSocketDebuggerUrl")
    if not ws_url:
        return False
    try:
        ws = WebSocket.connect(ws_url, timeout=timeout)
        try:
            ws.send_text(json.dumps({"id": 1, "method": "Browser.close"}))
            time.sleep(0.3)
        finally:
            ws.close()
    except Exception:
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if browser_version(port, timeout=0.5) is None:
            return True
        time.sleep(0.2)
    return False


class BrowserNotFound(RuntimeError):
    pass


class BrowserStartFailed(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# WebSocket (RFC 6455 客户端最小实现)
# --------------------------------------------------------------------------- #


class WebSocketError(RuntimeError):
    pass


class WebSocket:
    def __init__(self, host: str, port: int, path: str, timeout: float = 30.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self._buf = bytearray()
        self._closed = False
        self._handshake(host, port, path)

    @classmethod
    def connect(cls, ws_url: str, timeout: float = 30.0) -> "WebSocket":
        if not ws_url.startswith("ws://"):
            raise WebSocketError(f"仅支持本机 ws:// 调试地址，得到：{ws_url}")
        rest = ws_url[len("ws://"):]
        hostport, _, path = rest.partition("/")
        host, _, port_s = hostport.partition(":")
        return cls(host, int(port_s or 80), "/" + path, timeout=timeout)

    def _handshake(self, host: str, port: int, path: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WebSocketError("WebSocket 握手期间连接被关闭")
            data += chunk
            if len(data) > 65536:
                raise WebSocketError("WebSocket 握手响应过长")
        head, _, rest = data.partition(b"\r\n\r\n")
        first = head.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
        if " 101 " not in first + " ":
            raise WebSocketError(f"WebSocket 握手失败：{first}")
        if rest:
            self._buf.extend(rest)
        expected = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()).decode("ascii")
        if expected.encode("ascii") not in head:
            # 部分实现不返回或不标准，不阻断，仅忽略
            pass

    # -- 发送 -------------------------------------------------------------- #

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray()
        header.append(0x80 | opcode)
        length = len(payload)
        # 客户端帧必须掩码
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass

    # -- 接收 -------------------------------------------------------------- #

    def _read_exact(self, n: int, deadline: float) -> bytes:
        while len(self._buf) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("等待 CDP 消息超时")
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(max(4096, min(n - len(self._buf), 262144)))
            except socket.timeout:
                raise TimeoutError("等待 CDP 消息超时")
            if not chunk:
                raise WebSocketError("WebSocket 连接被对端关闭")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def recv_text(self, deadline: float) -> str:
        """读取一条完整文本消息（自动处理分片、ping/pong、close）。"""
        fragments: list[bytes] = []
        while True:
            b0, b1 = self._read_exact(2, deadline)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2, deadline))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8, deadline))[0]
            mask = self._read_exact(4, deadline) if masked else b""
            payload = self._read_exact(length, deadline) if length else b""
            if masked:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            if opcode == 0x9:  # ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                self._closed = True
                raise WebSocketError("浏览器关闭了调试连接")
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")


# --------------------------------------------------------------------------- #
# 同步 CDP 会话
# --------------------------------------------------------------------------- #


class CDPError(RuntimeError):
    def __init__(self, message: str, code: int = -1):
        super().__init__(message)
        self.code = code


class CDPSession:
    """单页同步 CDP 会话：call() 阻塞取结果，期间收到的其它消息作为事件缓存。"""

    def __init__(self, ws_url: str, timeout: float = 30.0):
        self.ws = WebSocket.connect(ws_url, timeout=timeout)
        self._next_id = 0
        self.events: list[dict] = []
        self.default_timeout = timeout

    def close(self) -> None:
        self.ws.close()

    def call(self, method: str, params: dict | None = None, timeout: float | None = None) -> dict:
        self._next_id += 1
        msg_id = self._next_id
        payload: dict[str, Any] = {"id": msg_id, "method": method}
        if params:
            payload["params"] = params
        self.ws.send_text(json.dumps(payload, ensure_ascii=False))
        deadline = time.monotonic() + (timeout if timeout is not None else self.default_timeout)
        while True:
            raw = self.ws.recv_text(deadline)
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if msg.get("id") == msg_id:
                if "error" in msg:
                    err = msg["error"]
                    raise CDPError(str(err.get("message") or err), int(err.get("code", -1)))
                return msg.get("result") or {}
            self._on_event(msg)

    def _on_event(self, msg: dict) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "Page.javascriptDialogOpening":
            # 自动接受 alert/confirm/beforeunload，避免阻塞页面
            try:
                self.call("Page.handleJavaScriptDialog", {"accept": True}, timeout=5)
            except Exception:
                pass
            return
        self.events.append({"method": method, "params": params})
        if len(self.events) > 500:
            del self.events[: len(self.events) - 300]

    def eval(self, expression: str, *, await_promise: bool = True, timeout: float | None = None, return_by_value: bool = True) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": await_promise,
                "returnByValue": return_by_value,
                "userGesture": True,
            },
            timeout=timeout,
        )
        if res.get("exceptionDetails"):
            det = res["exceptionDetails"]
            desc = (det.get("exception") or {}).get("description") or det.get("text") or "JS exception"
            raise CDPError(f"页面脚本异常：{desc}")
        if return_by_value:
            return (res.get("result") or {}).get("value")
        return (res.get("result") or {}).get("objectId")


def attach_page(port: int, url_prefix: str, create_url: str | None = None) -> CDPSession:
    """找到已打开的匹配页面并附上调试会话；没有则新开一个标签页。"""
    pages = list_pages(port)
    chosen: dict | None = None
    for tab in pages:
        url = str(tab.get("url") or "")
        if url.startswith(url_prefix):
            chosen = tab
            break
    if chosen is None:
        target = create_url or url_prefix
        try:
            # Chrome 111+ 的 /json/new 只接受 PUT
            chosen = http_json(port, "/json/new?" + urllib.parse.quote(target, safe=":/?=&"), method="PUT")
        except Exception:
            chosen = None
    if chosen is None and pages:
        chosen = pages[0]
    if not chosen or not chosen.get("webSocketDebuggerUrl"):
        raise CDPError("无法获取浏览器页面调试地址")
    return CDPSession(str(chosen["webSocketDebuggerUrl"]))

#!/usr/bin/env python3
"""
doctor.py — Windows 版 GeminiDock 环境体检（对应原版 scripts/doctor.sh）。

检查项：Python 版本、核心文件、CLI 版本、自检（check）、MCP 握手、桌面应用/已连接目录、宿主配置。
用法:
  python scripts/doctor.py [--backend native|web|auto] [--skip-check]
退出码: 0 全通过（允许 WARN）；1 存在 FAIL。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CLI = REPO / "geminidock.py"
MCP = REPO / "mcp_server.py"
sys.path.insert(0, str(REPO))


class Report:
    def __init__(self) -> None:
        self.p = 0
        self.w = 0
        self.f = 0

    def ok(self, item: str, detail: str = "") -> None:
        self.p += 1
        print(f"  [PASS] {item}" + (f" — {detail}" if detail else ""))

    def warn(self, item: str, detail: str = "") -> None:
        self.w += 1
        print(f"  [WARN] {item}" + (f" — {detail}" if detail else ""))

    def fail(self, item: str, detail: str = "") -> None:
        self.f += 1
        print(f"  [FAIL] {item}" + (f" — {detail}" if detail else ""))


def _run(cmd: list[str], timeout: float = 150.0) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)


def check_mcp(report: Report) -> None:
    try:
        proc = subprocess.Popen(
            [sys.executable, str(MCP)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
        )
    except Exception as exc:  # noqa: BLE001
        report.fail("MCP 服务启动", str(exc))
        return
    try:
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n")
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n")
        proc.stdin.flush()
        lines: dict[int, dict] = {}
        end = time.time() + 10
        while time.time() < end and len(lines) < 2:
            line = proc.stdout.readline()
            if not line:
                break
            try:
                obj = json.loads(line)
                if "id" in obj:
                    lines[obj["id"]] = obj
            except Exception:
                pass
        tools = [t.get("name") for t in lines.get(2, {}).get("result", {}).get("tools", [])]
        if lines.get(1) and tools == ["dispatch", "followup", "status"]:
            report.ok("MCP 握手", f"initialize ok，tools={tools}")
        else:
            report.fail("MCP 握手", f"响应异常：tools={tools}")
    except Exception as exc:  # noqa: BLE001
        report.fail("MCP 握手", str(exc))
    finally:
        try:
            proc.stdin.close()
            proc.wait(timeout=3)
        except Exception:
            proc.kill()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GeminiDock-Win 环境体检")
    parser.add_argument("--backend", default="auto", choices=["auto", "native", "web"])
    parser.add_argument("--skip-check", action="store_true", help="跳过会启动浏览器/附着应用的 check 步骤")
    args = parser.parse_args(argv)
    report = Report()
    print("GeminiDock-Win 体检")

    if sys.version_info >= (3, 9):
        report.ok("Python 版本", sys.version.split()[0])
    else:
        report.fail("Python 版本", f"{sys.version.split()[0]} < 3.9")

    missing = [p.name for p in (CLI, MCP, REPO / "gd_native.py", REPO / "gd_cdp.py", REPO / "gd_web.py") if not p.is_file()]
    if missing:
        report.fail("核心文件", "缺失：" + ", ".join(missing))
    else:
        report.ok("核心文件", "geminidock.py / mcp_server.py / gd_native.py / gd_cdp.py / gd_web.py")

    try:
        r = _run([sys.executable, str(CLI), "version"], timeout=20)
        if r.returncode == 0 and r.stdout.strip():
            report.ok("CLI 可运行", r.stdout.strip())
        else:
            report.fail("CLI 可运行", (r.stderr or r.stdout or "").strip()[:160])
    except Exception as exc:  # noqa: BLE001
        report.fail("CLI 可运行", str(exc))

    try:
        import gd_native as gn

        exe = gn.app_exe()
        if gn.native_installed():
            report.ok("Gemini 桌面应用", f"{exe} v{gn.app_version()}" + ("（运行中）" if gn.find_main_window() else "（未运行）"))
            alias = gn.user_alias()
            mounts = gn.connected_mounts()
            if mounts:
                report.ok("已连接文件夹", f"账号 {alias or '-'}：" + "、".join(mounts))
            else:
                report.warn("已连接文件夹", "当前账号无已连接目录（任务模式不可用；可用对话模式或先在应用里连接目录）")
        else:
            report.warn("Gemini 桌面应用", "未安装；auto 将回退到 web 后端")
    except Exception as exc:  # noqa: BLE001
        report.warn("Gemini 桌面应用", f"检测失败：{exc}")

    if args.skip_check:
        report.warn("后端自检", "--skip-check，已跳过")
    else:
        try:
            r = _run([sys.executable, str(CLI), "check", "--backend", args.backend], timeout=180)
            tail = (r.stdout or "").strip().splitlines()[-8:]
            if r.returncode == 0:
                report.ok("后端自检", f"check --backend {args.backend} 通过")
            else:
                report.fail("后端自检", f"rc={r.returncode}：" + " | ".join(tail[-3:])[:260])
        except Exception as exc:  # noqa: BLE001
            report.fail("后端自检", str(exc))

    check_mcp(report)

    # 宿主配置检查
    home = Path.home()
    found = []
    for path in (home / ".cursor" / "mcp.json", home / ".gemini" / "config" / "mcp_config.json"):
        if path.is_file():
            try:
                txt = path.read_text(encoding="utf-8-sig", errors="replace")
                if str(MCP) in txt or "mcp_server.py" in txt:
                    found.append(path.name)
            except OSError:
                pass
    codex_cfg = home / ".codex" / "config.toml"
    if codex_cfg.is_file():
        try:
            if str(MCP) in codex_cfg.read_text(encoding="utf-8-sig", errors="replace"):
                found.append("config.toml")
        except OSError:
            pass
    if found:
        report.ok("宿主 MCP 配置", "已检测到：" + ", ".join(found))
    else:
        report.warn("宿主 MCP 配置", "尚未检测到任何宿主的 geminidock-win 配置（可运行 scripts/setup_agent.py）")

    print(f"\n体检汇总: PASS={report.p} WARN={report.w} FAIL={report.f}")
    return 0 if report.f == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

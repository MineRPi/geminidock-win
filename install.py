#!/usr/bin/env python3
"""
install.py — Windows 版 GeminiDock 安装脚本（无需管理员权限）。

在用户目录生成 geminidock.cmd 与 gemini-app-run.cmd 两个包装器，指向本仓库的 geminidock.py。
用法:
  python install.py                 # 生成包装器到 %USERPROFILE%\\.local\\bin
  python install.py --dry-run       # 只打印将写入的文件
  python install.py --add-path      # 生成后把该目录追加到当前用户的 PATH（注册表 HKCU）
  python install.py --prefix D:\\tools\\bin
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent
CLI = REPO / "geminidock.py"


def default_prefix() -> Path:
    if os.name == "nt":
        base = os.environ.get("USERPROFILE") or str(Path.home())
        return Path(base) / ".local" / "bin"
    return Path.home() / ".local" / "bin"


def wrapper_text(python_exe: str) -> str:
    return f'@echo off\r\nsetlocal\r\n"{python_exe}" -X utf8 "{CLI}" %*\r\n'


def add_to_user_path(prefix: Path) -> bool:
    if os.name != "nt":
        print("非 Windows 系统：请自行把目录加入 PATH：" + str(prefix))
        return True
    import winreg

    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE)
    try:
        try:
            cur, typ = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            cur, typ = "", winreg.REG_EXPAND_SZ
        parts = [p for p in str(cur).split(";") if p]
        target = str(prefix)
        if any(os.path.normcase(os.path.normpath(p)) == os.path.normcase(os.path.normpath(target)) for p in parts):
            print(f"  [OK] PATH 已包含 {target}")
            return True
        new = ";".join(parts + [target])
        winreg.SetValueEx(key, "Path", 0, typ or winreg.REG_EXPAND_SZ, new)
        print(f"  [OK] 已把 {target} 追加到用户 PATH（新开终端生效）")
        return True
    finally:
        winreg.CloseKey(key)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GeminiDock-Win 安装脚本")
    parser.add_argument("--prefix", help="包装器安装目录（默认 %%USERPROFILE%%\\.local\\bin）")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--add-path", action="store_true", help="把安装目录加入用户 PATH（仅 Windows）")
    args = parser.parse_args(argv)

    if not CLI.is_file():
        print(f"[X] 找不到 {CLI}")
        return 1
    python_exe = sys.executable
    prefix = Path(args.prefix).expanduser() if args.prefix else default_prefix()
    print(f"GeminiDock-Win 安装\n  Python : {python_exe}\n  仓库   : {REPO}\n  包装器 : {prefix}")

    try:
        r = subprocess.run([python_exe, str(CLI), "version"], capture_output=True, text=True, encoding="utf-8", timeout=30)
        print("  " + (r.stdout or r.stderr or "").strip())
    except Exception as exc:  # noqa: BLE001
        print(f"  [WARN] 版本自检失败：{exc}")

    names = ["geminidock.cmd", "gemini-app-run.cmd"]
    text = wrapper_text(python_exe)
    for name in names:
        target = prefix / name
        if args.dry_run:
            print(f"  [dry-run] 将写入 {target}：\n    " + text.strip().replace("\r\n", " ").replace("\n", " "))
        else:
            prefix.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="ascii", newline="")
            print(f"  [OK] 已写入 {target}")

    if args.add_path:
        if args.dry_run:
            print(f"  [dry-run] 将把 {prefix} 追加到用户 PATH")
        else:
            add_to_user_path(prefix)
    else:
        print(f"提示：若想在任意终端直接输入 geminidock，请把 {prefix} 加入 PATH，或重跑 install.py --add-path")
    print("完成。先开一个新终端，运行：geminidock check")
    return 0


if __name__ == "__main__":
    sys.exit(main())

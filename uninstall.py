#!/usr/bin/env python3
"""
uninstall.py — 卸载 Windows 版 GeminiDock 生成的 CLI 包装器。

用法:
  python uninstall.py                      # 删除 %USERPROFILE%\\.local\\bin 下的 geminidock.cmd / gemini-app-run.cmd
  python uninstall.py --dry-run
  python uninstall.py --all                # 额外清理本工具写入的已知宿主 MCP 配置项（保留其它配置）
说明：不会删除你的任务记录/状态目录（%LOCALAPPDATA%\\GeminiDock-Win）；如需清除请手动删除。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent
MCP_SERVER = REPO / "mcp_server.py"
NAMES = ("geminidock.cmd", "gemini-app-run.cmd")


def default_prefix() -> Path:
    if os.name == "nt":
        base = os.environ.get("USERPROFILE") or str(Path.home())
        return Path(base) / ".local" / "bin"
    return Path.home() / ".local" / "bin"


def remove_wrappers(prefix: Path, dry_run: bool) -> int:
    removed = 0
    for name in NAMES:
        target = prefix / name
        if not target.exists():
            continue
        if dry_run:
            print(f"  [dry-run] 将删除 {target}")
            continue
        try:
            target.unlink()
            print(f"  [OK] 已删除 {target}")
            removed += 1
        except OSError as exc:
            print(f"  [WARN] 删除 {target} 失败：{exc}")
    if not removed and not dry_run:
        print(f"未找到包装器（{prefix}）")
    return removed


def _mentions_our_server(blob: str) -> bool:
    """判断文本（JSON/TOML 转义或原始路径）是否指向本仓库的 mcp_server.py。"""
    if "mcp_server.py" not in blob:
        return False
    low = blob.lower()
    repo_variants = {
        str(REPO).replace("\\", "/").lower(),
        str(REPO).replace("\\", "\\\\").lower(),
        str(REPO).replace("\\", "\\\\").replace("/", "\\").lower(),
    }
    return any(v in low for v in repo_variants if v)


def clean_json_host(path: Path, dry_run: bool) -> None:
    if not path.is_file():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        return
    changed = False
    for key in list(servers.keys()):
        entry = servers.get(key)
        try:
            blob = json.dumps(entry, ensure_ascii=False)
        except Exception:
            blob = str(entry)
        if _mentions_our_server(blob):
            if dry_run:
                print(f"  [dry-run] 将从 {path} 移除 MCP 配置项「{key}」")
            else:
                servers.pop(key, None)
                changed = True
    if changed and not dry_run:
        path.with_suffix(path.suffix + ".bak").write_bytes(path.read_bytes())
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"  [OK] 已从 {path} 移除本工具的 MCP 配置项")


def clean_codex(dry_run: bool) -> None:
    path = Path.home() / ".codex" / "config.toml"
    if not path.is_file():
        return
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return
    if not _mentions_our_server(text):
        return
    blocks: list[list[str]] = []
    cur: list[str] = []
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if cur:
                blocks.append(cur)
            cur = [line]
        else:
            cur.append(line)
    if cur:
        blocks.append(cur)
    kept: list[list[str]] = []
    changed = False
    for block in blocks:
        header = block[0].strip()
        blob = "\n".join(block)
        if header.startswith("[mcp_servers.") and _mentions_our_server(blob):
            if dry_run:
                print(f"  [dry-run] 将从 {path} 移除 {header}")
            changed = True
            continue
        kept.append(block)
    if changed and not dry_run:
        path.with_suffix(path.suffix + ".bak").write_bytes(path.read_bytes())
        new_text = "\n".join("\n".join(b).rstrip() for b in kept).rstrip() + "\n"
        path.write_text(new_text, encoding="utf-8")
        print(f"  [OK] 已从 {path} 移除本工具的 MCP 配置项")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GeminiDock-Win 卸载脚本")
    parser.add_argument("--prefix", help="包装器目录（默认 %%USERPROFILE%%\\.local\\bin）")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--all", action="store_true", help="同时清理本工具写入的宿主 MCP 配置项")
    args = parser.parse_args(argv)
    prefix = Path(args.prefix).expanduser() if args.prefix else default_prefix()
    remove_wrappers(prefix, args.dry_run)
    if args.all:
        home = Path.home()
        clean_json_host(home / ".cursor" / "mcp.json", args.dry_run)
        clean_json_host(home / ".gemini" / "config" / "mcp_config.json", args.dry_run)
        clean_codex(args.dry_run)
    print("完成。状态目录不会被删除；如需彻底清理请手动删除 %LOCALAPPDATA%\\GeminiDock-Win。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

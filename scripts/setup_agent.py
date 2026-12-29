#!/usr/bin/env python3
"""
setup_agent.py — 把 geminidock-win 的 stdio MCP 服务幂等写入本机已安装的宿主配置。

用法:
  python scripts/setup_agent.py --agent all
  python scripts/setup_agent.py --agent cursor
  python scripts/setup_agent.py --agent codex --dry-run
  python scripts/setup_agent.py --agent claude antigravity

修改前会自动备份为 *.bak；--dry-run 只打印将要写入的内容，不改任何文件。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
MCP_SERVER = REPO_DIR / "mcp_server.py"
DEFAULT_NAME = "geminidock-win"


def _mcp_entry(python_exe: str, name: str) -> dict:
    return {
        "command": python_exe,
        "args": [str(MCP_SERVER)],
        "env": {"PYTHONIOENCODING": "utf-8"},
    }


def _backup_if_needed(path: Path, dry_run: bool) -> None:
    if path.is_file() and not dry_run:
        bak = path.with_suffix(path.suffix + ".bak")
        try:
            bak.write_bytes(path.read_bytes())
        except OSError:
            pass


def _merge_json_config(path: Path, python_exe: str, name: str, dry_run: bool) -> bool:
    data: dict = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception as exc:  # noqa: BLE001
            print(f"  [WARN] 读取 {path} 失败（{exc}），跳过以保护原文件")
            return False
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    entry = _mcp_entry(python_exe, name)
    unchanged = servers.get(name) == entry
    servers[name] = entry
    data["mcpServers"] = servers
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if dry_run:
        print(f"  [dry-run] 将写入 {path}：")
        print("    " + text.replace("\n", "\n    ")[:600])
        return True
    if unchanged:
        print(f"  [OK] {path} 已包含相同配置（无需修改）")
        return True
    _backup_if_needed(path, dry_run)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    print(f"  [OK] 已写入 {path}" + (f"（备份 {path.name}.bak）" if path.with_suffix(path.suffix + '.bak').is_file() else ""))
    return True


def _toml_value(v) -> str:
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{k} = {_toml_value(val)}" for k, val in v.items()) + " }"
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def _merge_codex_toml(path: Path, python_exe: str, name: str, dry_run: bool) -> bool:
    block = (
        f"\n[mcp_servers.{name}]\n"
        f"command = {_toml_value(python_exe)}\n"
        f"args = {_toml_value([str(MCP_SERVER)])}\n"
        f"env = {_toml_value({'PYTHONIOENCODING': 'utf-8'})}\n"
        f"tool_timeout_sec = 3600\n"
    )
    old_text = ""
    if path.is_file():
        try:
            old_text = path.read_text(encoding="utf-8-sig")
        except OSError:
            old_text = ""
    header_re = re.compile(rf"(?m)^\[mcp_servers\.{re.escape(name)}\]\s*$")
    if header_re.search(old_text):
        # 已有同名表：替换到下一个表头或文件末尾
        lines = old_text.splitlines()
        start = next(i for i, ln in enumerate(lines) if ln.strip() == f"[mcp_servers.{name}]")
        end = len(lines)
        for j in range(start + 1, len(lines)):
            if lines[j].lstrip().startswith("[") and lines[j].lstrip().endswith("]"):
                end = j
                break
        new_lines = lines[:start] + block.strip("\n").splitlines() + lines[end:]
        new_text = "\n".join(new_lines).rstrip() + "\n"
    else:
        new_text = (old_text.rstrip() + "\n" + block) if old_text.strip() else block.lstrip("\n")
    if dry_run:
        print(f"  [dry-run] 将写入 {path}：")
        print("    " + block.strip().replace("\n", "\n    ")[:600])
        return True
    if path.is_file() and new_text == old_text:
        print(f"  [OK] {path} 已包含相同配置（无需修改）")
        return True
    _backup_if_needed(path, dry_run)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new_text, encoding="utf-8")
    print(f"  [OK] 已写入 {path}")
    return True


def _setup_claude(python_exe: str, name: str, dry_run: bool) -> bool:
    exe = shutil.which("claude")
    cmd = ["claude", "mcp", "add", "-s", "user", name, python_exe, str(MCP_SERVER)]
    if dry_run:
        print(f"  [dry-run] 将运行：{' '.join(cmd)}")
        return True
    if not exe:
        print("  [WARN] 未找到 claude CLI；请安装 Claude Code 后重跑，或手动把下面的配置加入其 MCP 配置：")
        print(f"    {json.dumps({'mcpServers': {name: _mcp_entry(python_exe, name)}}, ensure_ascii=False)}")
        return False
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    except Exception as exc:  # noqa: BLE001
        print(f"  [WARN] 调用 claude 失败：{exc}")
        return False
    if proc.returncode == 0:
        print(f"  [OK] 已通过 claude CLI 注册用户级 MCP「{name}」")
        return True
    err = (proc.stderr or proc.stdout or "").strip()
    if "already exists" in err.lower():
        print(f"  [OK] claude 已注册过「{name}」（也可用 claude mcp remove {name} 后重配）")
        return True
    print(f"  [WARN] claude mcp add 失败：{err[:300]}")
    return False


def configure_agent(agent: str, python_exe: str, name: str, dry_run: bool) -> bool:
    home = Path.home()
    if agent == "cursor":
        print(f"[cursor] {home / '.cursor' / 'mcp.json'}")
        return _merge_json_config(home / ".cursor" / "mcp.json", python_exe, name, dry_run)
    if agent == "antigravity":
        print(f"[antigravity] {home / '.gemini' / 'config' / 'mcp_config.json'}")
        return _merge_json_config(home / ".gemini" / "config" / "mcp_config.json", python_exe, name, dry_run)
    if agent == "codex":
        print(f"[codex] {home / '.codex' / 'config.toml'}")
        return _merge_codex_toml(home / ".codex" / "config.toml", python_exe, name, dry_run)
    if agent == "claude":
        print("[claude] claude mcp add -s user")
        return _setup_claude(python_exe, name, dry_run)
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="配置宿主 MCP（cursor / codex / claude / antigravity）")
    parser.add_argument("--agent", required=True, help="cursor | codex | claude | antigravity | all")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--name", default=DEFAULT_NAME, help=f"MCP 服务名（默认 {DEFAULT_NAME}）")
    parser.add_argument("--python", default=sys.executable, help="写入配置的 Python 可执行文件（默认当前解释器）")
    args = parser.parse_args(argv)

    if not MCP_SERVER.is_file():
        print(f"[X] 找不到 {MCP_SERVER}")
        return 1
    agents = ["cursor", "codex", "claude", "antigravity"] if args.agent == "all" else [args.agent]
    ok = True
    for agent in agents:
        ok = configure_agent(agent, args.python, args.name, args.dry_run) and ok
    print("完成。请完全退出并重开对应宿主，使 MCP 生效。")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

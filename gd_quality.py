"""gd_quality.py — 交回自检（--quality-gate）：机检 result.md 的规范格式与验收标准，不达标时自动追问补全。

对齐 macOS 原版 GeminiDock v1.5.0：
  · 启用条件：`--quality-gate`、环境变量 `GEMINI_APP_QUALITY_GATE` / `GEMINIDOCK_QUALITY_GATE` 为 1/0，
    或任务书里出现「状态: ok|partial|blocked」约定（自动启用）；
  · 机检内容：
      1) 首行必须是「状态: ok|partial|blocked」；
      2) 必须包含五段式章节：结果 / 改动 / 验证 / 没做完 / 要我接手；
      3) 任务书「## 怎么算过 / 验收标准 / 验收」里用反引号点名的文件必须存在（跳过 brief.md / result.md）；
      4) 该验收段提到测试/通过时，「验证」段必须给出具体数字/命令证据；
  · 不达标：去掉 result.md 末尾的 DONE → 追问（最多 2 轮）→ 仍不达标则首行降级为「状态: partial」并追加未过项说明与 DONE。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

MAX_QUALITY_FOLLOWUPS = 2
QUALITY_REQUIRED_SECTIONS = ("结果", "改动", "验证", "没做完", "要我接手")

_STATUS_LINE_RE = re.compile(r"^(?:[#>*\-\s]*)状态\s*[:：]\s*(ok|partial|blocked|完成|部分完成|停下|关卡|没做成)\b", re.IGNORECASE)


def _env_raw() -> str:
    return (os.environ.get("GEMINI_APP_QUALITY_GATE") or os.environ.get("GEMINIDOCK_QUALITY_GATE") or "").strip().lower()


def is_quality_gate_forced(args) -> bool | None:
    """显式开关：True / False；未显式指定返回 None（再看任务书约定）。"""
    env_val = _env_raw()
    if getattr(args, "quality_gate", False) or env_val in ("1", "true", "yes", "on"):
        return True
    if env_val in ("0", "false", "no", "off"):
        return False
    return None


def should_enable_quality_gate(args, brief_path) -> bool:
    forced = is_quality_gate_forced(args)
    if forced is not None:
        return forced
    try:
        text = Path(brief_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return "状态: ok|partial|blocked" in text


def check_result_quality(result_path, brief_path, project_dir) -> tuple[bool, list[str]]:
    """机检 result.md。返回 (是否通过, 不通过项列表)。"""
    issues: list[str] = []
    rp = Path(result_path)
    bp = Path(brief_path)
    pd = Path(project_dir)
    try:
        text = rp.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, [f"无法读取 result.md：{exc}"]
    non_empty = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not non_empty:
        return False, ["result.md 内容为空"]
    first_line = non_empty[0]
    if not _STATUS_LINE_RE.match(first_line):
        issues.append(f"首行缺少规范状态（需为「状态: ok|partial|blocked」，当前首行：{first_line[:50]}）")

    missing_sections = []
    for sec in QUALITY_REQUIRED_SECTIONS:
        if not re.search(rf"(?m)^\s*(?:#{{1,4}}\s*|\*\*|[-*]\s*)?{re.escape(sec)}(?:\*\*|\s*[:：]|\s*$)", text):
            missing_sections.append(sec)
    if missing_sections:
        issues.append(f"缺少五段式章节：{'、'.join(missing_sections)}")

    try:
        brief_text = bp.read_text(encoding="utf-8", errors="replace")
    except OSError:
        brief_text = ""
    if brief_text:
        m = re.search(r"(?ms)^##\s*(?:怎么算过|验收标准|验收)\s*$(.*?)(?:^##\s+|\Z)", brief_text)
        if m:
            criteria = m.group(1)
            file_candidates = re.findall(
                r"`([A-Za-z0-9_./\\-]+\.(?:txt|diff|json|csv|md|py|ps1|cmd|bat|sh|swift|yaml|yml|toml|js|ts))`",
                criteria,
            )
            checked_files: set[str] = set()
            for rel in file_candidates:
                norm = rel.replace("\\", "/")
                if norm in checked_files or norm.startswith("/") or ".." in norm or "*" in norm:
                    continue
                base = os.path.basename(norm)
                if base in ("brief.md", "result.md"):
                    continue
                checked_files.add(norm)
                if not (pd / norm).exists():
                    issues.append(f"验收要求的文件不存在：{norm}")
            if re.search(r"(测试|单测|pytest|test|通过)", criteria, re.IGNORECASE):
                ver_stop = (
                    r"(?=^\s*(?:#{1,6}\s+|(?:[-*]\s*)?\*\*(?:结果|改动|验证|没做完|要我接手)(?:\*\*|\s*[:：]|\s*$)"
                    r"|(?:[-*]\s*)?(?:结果|改动|没做完|要我接手)(?:\s*[:：]|\s*$))|\Z)"
                )
                ver_m = re.search(
                    r"(?ms)^\s*(?:#{1,6}\s+|\*\*)?验证(?:\*\*|\s*[:：]|\s*$)(.*?)" + ver_stop,
                    text,
                ) or re.search(
                    r"(?ms)^\s*[-*]\s*(?:\*\*)?验证(?:\*\*|\s*[:：]|\s*$)(.*?)" + ver_stop,
                    text,
                )
                ver_body = ver_m.group(1) if ver_m else ""
                if not re.search(r"\d+", ver_body):
                    issues.append("「验证」段缺少具体数字/命令验证证据")
    return len(issues) == 0, issues


def strip_trailing_done(result_path) -> None:
    """去掉 result.md 末行 DONE，便于追问补全后再由模型写回 DONE。"""
    rp = Path(result_path)
    try:
        lines = rp.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and lines[-1].strip().strip("`*_ \t\r") == "DONE":
        lines.pop()
    try:
        rp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    except OSError:
        pass


def downgrade_result_to_partial(result_path, issues: list[str]) -> None:
    """追问达到上限仍不合格时，把 result.md 首行降级为「状态: partial」并注明未过项。"""
    rp = Path(result_path)
    try:
        text = rp.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    lines = text.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    has_done = bool(lines and lines[-1].strip().strip("`*_ \t\r") == "DONE")
    if has_done:
        lines.pop()
    first_idx = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if first_idx is not None and re.match(r"^(?:[#>*\-\s]*)状态\s*[:：]", lines[first_idx].strip()):
        lines[first_idx] = "状态: partial"
    else:
        lines.insert(0, "状态: partial")
    lines.append("")
    lines.append(f"[自动自检降级] 追问 {MAX_QUALITY_FOLLOWUPS} 轮后仍未满足：{'；'.join(issues)}")
    lines.append("DONE")
    try:
        rp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass


def _rel_result_path(project_dir, mount_dir: str, task_id: str) -> str:
    proj = os.path.realpath(str(project_dir))
    mount = os.path.realpath(mount_dir) if mount_dir else proj
    if os.path.normcase(mount) == os.path.normcase(proj):
        return f".gemini-task/{task_id}/result.md"
    rel = os.path.relpath(proj, mount).replace("\\", "/")
    return f"{rel}/.gemini-task/{task_id}/result.md"


def build_quality_followup_prompt(project_dir, mount_dir: str, task_id: str, issues: list[str], round_idx: int) -> str:
    """任务模式（Gemini 能读写文件夹）的交回自检追问词：要求更新 result.md 并写回 DONE。"""
    rel_result = _rel_result_path(project_dir, mount_dir, task_id)
    bullet_issues = "；".join(issues)
    return (
        f"【交回自检未过·第 {round_idx}/{MAX_QUALITY_FOLLOWUPS} 轮追问】"
        f"请对照 brief.md 修复以下缺失项：{bullet_issues}。"
        f"请更新 {rel_result}（首行必须为「状态: ok|partial|blocked」，含「结果 / 改动 / 验证 / 没做完 / 要我接手」五段），"
        f"补全后最后一行单独写 DONE。"
    )


def build_quality_followup_chat_prompt(project_dir, task_id: str, issues: list[str], round_idx: int) -> str:
    """对话模式（Gemini 不能访问磁盘）的交回自检追问词：要求直接重发完整修订版回答。"""
    bullet_issues = "；".join(issues)
    return (
        f"【交回自检未过·第 {round_idx}/{MAX_QUALITY_FOLLOWUPS} 轮追问】上一版回答未满足交回规范：{bullet_issues}。\n"
        "请直接重新输出完整、修订后的最终答案（不要只给差异，不要寒暄、不要过程说明）：\n"
        "1) 第一行必须是「状态: ok|partial|blocked」；\n"
        "2) 必须包含以下五个章节：结果 / 改动 / 验证 / 没做完 / 要我接手；\n"
        "3) 逐条修复上面列出的缺失项，保留此前已经正确的全部内容。\n"
        f"任务 ID：{task_id}"
    )

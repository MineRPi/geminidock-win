---
name: gemini-app
description: 把独立的代码编写、重构、调研或排查任务派给本机 Gemini 桌面版（Task 模式）在后台执行，拿回结果或在后续任务里续做。
---

# 用本机 Gemini App 当子代理（Windows）

当需要把一件独立的活（实现功能、写测试、代码审查、仓内调研）分派给本机 Windows 版 Gemini 桌面应用的 **任务（Task）模式**时，使用 `geminidock`（或已配置的 `geminidock-win` MCP 工具）。

## 适用与限制

- **适用**：目标目录位于 Gemini 应用已连接的文件夹内（`geminidock resolve-mount --dir <目录>` 返回 `exact`/`parent`）；任务可独立在项目目录内读写文件并跑本地命令。
- **不适用 / 改走对话模式**：
  - 目标目录不在任何已连接目录内（`unconnected`）——可以派发，但只会走「对话模式」，任务书内联、回答为纯文本，不能读写本地文件。
  - 任务需要联网（`curl`、`npm install`、`git push`、`gh`、`ssh` 等宿主鉴权命令）——这些由宿主主 Agent 执行；Gemini 侧可使用其内置网页搜索。
- **界面行为**：键入提示词时会短暂把 Gemini 窗口提到前台（Windows 下 Electron 输入只能靠真实焦点 + `SendInput`）；任务模式用一次真实鼠标点击打开「文件夹」选择器；对话模式等待回答期间窗口保持可见，结束后恢复原最小化/前台状态。不是 macOS 原版那种 100% 零前台操作。

## 先确认目录已连接

```powershell
python geminidock.py resolve-mount --dir "D:\path\to\project"
# 输出「匹配方式: parent/exact」才能使用任务模式；unconnected 时请先在 Gemini 应用 → 任务模式 → 文件夹 → 添加新文件夹 里连接父目录
```

## 怎么写任务书（brief.md）

写一个临时 `.md` 文件（例如 `D:\tmp\gemini-brief.md`），包含：

1. **目标与背景**：要改什么、解决什么问题。
2. **明确范围与约束**：允许改哪些文件/目录、禁止做什么。
3. **验收标准**：要求它跑哪些测试/命令，并把实测结果写进交付。
4. **交接约定**（`geminidock` 开场词会自动补充，也可在任务书里重申）：结果写入任务目录的 `result.md`，全部完成后最后一行写 `DONE`。

## 派活、读结果与追问

1. **派一件新活并等待结果**（默认超时 15 分钟；退出码 0 时 stdout 最后一行是 `result.md` 绝对路径；可用 `--model` 指定模型）：

```powershell
python geminidock.py --dir "D:\projects\my-app" --brief "D:\tmp\gemini-brief.md" --timeout 20 [--model Neon]
```

拿到 `result.md` 路径后直接读取验收。若使用 MCP：`dispatch(dir, brief_text, timeout_min, model, background, wait_seconds)`。返回 `status: "running"` 时**切勿重派**，稍后用 `status(task_id=...)` 回收。

2. **继续追问 / 补改**：

```powershell
python geminidock.py --dir "D:\projects\my-app" --conv-id <conv_id> --brief "D:\tmp\followup.md"
```

或 MCP `followup(conv_id, dir, text, model, background, wait_seconds)`。
- 对话模式（`app-<tid>`）会在当前应用对话里续聊并校验「任务 ID」指纹；
- **任务模式的追问会新开一个任务对话**（重新挂载文件夹），并把提示词指向上一轮任务目录的 `result.md` 作为上下文（应用在任务完成时会断开该会话的文件夹连接）。

3. **查状态与按 ID 回收**：

```powershell
python geminidock.py status --all
python geminidock.py status --json
```

MCP 下调用 `status(task_id="<task_id>")` 直接拿结构化状态与最新 `result.md`。

## 常用辅助

```powershell
python geminidock.py models                      # 当前模型 / 可选模型
python geminidock.py read-model                  # JSON: model_readable / model_tier
python geminidock.py check                       # 双后端自检
python geminidock.py dump                        # 状态与最近任务 JSON
python geminidock.py resolve-mount --dir <目录> [--json]
python geminidock.py conv-health --conv-id <id> [--json]
python geminidock.py conv-activity --conv-id <id>
```

模型（native）：对话模式 `自动` / `Helium`（日常）/ `Neon`（深入分析）/ `Carbon`（代码和复杂工作）；任务模式只有 `Helium` / `Neon` / `Carbon`。别名 `auto/helium/neon/carbon` 可用。Neon 较慢（1–6 分钟），保留默认 15 分钟超时即可。

## 常见退出码

- `0`：成功，读 stdout 末尾的 `result.md`。
- `2`：参数错误（目录/任务书/附件不存在，或 `--native-mode task` 但目录未连接）。
- `11`：Gemini 桌面应用/浏览器不可用、未登录、页面异常。
- `12`：会话或任务模式异常（新建对话、切换任务模式、附加文件夹失败）。
- `13`：指定的 `conv_id` 不存在 / 与后端不匹配，或目录未连接（resolve-mount 之外的命令）。
- `14`：发送提示词失败；若错误含 `MAYBE_SENT`，说明可能已发送但未确认，先检查应用当前对话再决定是否重派。
- `18`：`conv-health` 认为会话不健康（仍在运行 / 失败 / 找不到），建议改用新派。
- `124`：总超时，先读已有部分 `result.md` 再用 `--conv-id` 或新派补做。

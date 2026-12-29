# GeminiDock-Win

把浏览器里的 **Gemini 网页版** 变成零弹窗、可后台调用的 **CLI + MCP 子代理**，接口对齐 macOS 原版 [GeminiDock](https://github.com/hejingzhouai/geminidock)。

- **零第三方依赖**：只用 Python 标准库（内置了一个最小 WebSocket/CDP 客户端）+ 你电脑上的 Chrome / Edge
- **接口兼容**：同样的 `--dir / --brief / --conv-id / --timeout / --model`、同样的 `.gemini-task/<task_id>/result.md`（末行 `DONE`）、同样的 MCP 工具 `dispatch / followup / status`
- **真后台**：默认无头（headless）模式跑在隔离的独立浏览器配置里，不抢前台、不碰你日常的 Chrome 窗口和登录态

> **为什么不是照搬？** 原版靠 macOS 的辅助功能 API（`AXUIElement`）驱动 `/Applications/Gemini.app` 的任务模式并挂载本地目录。Google 已在 2026-09-10 推出官方 Windows 版 Gemini 桌面应用（`GeminiSetup.exe`，Electron 应用，装在 `%LOCALAPPDATA%\Google\Gemini`），并在 2026-12-15 给它加上了任务模式的"连接本机文件夹"（仅限 18+ 个人 Google 账号，且不含 EEA／英国／瑞士／尼日利亚）。本项目的 v1 走的是另一条更通用的路：**不依赖任何桌面应用**，直接用 **Chrome DevTools Protocol 驱动 gemini.google.com** —— 任务书内容内联进消息发给 Gemini，回答文本由宿主程序提取并落盘为 `result.md`。好处是免安装 Gemini 桌面应用、访客模式也能跑、跨账号/地区不受桌面应用功能门槛限制；代价是 Gemini 看不到本地磁盘，成果是文本而不是它自己写盘。驱动 Windows 原生桌面应用（Electron → CDP/UIA）的后端留作后续方向。

---

## 1. 环境要求

| 项 | 要求 |
|---|---|
| 系统 | Windows 10 / 11 |
| Python | 3.9+（实测 3.13） |
| 浏览器 | Chrome 或 Edge（自动探测，或 `GEMINIDOCK_BROWSER` 指定） |
| 网络 | 能访问 `gemini.google.com`（与浏览器日常访问条件一致） |

无需 `pip install` 任何东西。

## 2. 第一次使用

```powershell
cd <geminidock-win 所在目录>

# 1) 自检：浏览器、调试端口、页面可达性、是否已登录
python geminidock.py check

# 2) 登录（可选但推荐）：会打开一个独立的 Chrome 窗口，
#    在里面登录 Google 账号后回到终端按回车
python geminidock.py login
```

- **访客模式也能用**：`check` 显示"访客模式"时仍可直接派发（实测可用），但对话只保存在当前标签页，重启或新建对话就找不回来；登录后会话历史才可保留、能力更完整。
- `login` 用的是独立配置目录 `%LOCALAPPDATA%\GeminiDock-Win\chrome-profile`，和你日常 Chrome 互不影响。

## 3. 派发任务（CLI）

先写一份任务书 `brief.md`（模板见 `examples/brief-template.md`），然后：

```powershell
python geminidock.py --dir "D:\my-project" --brief "D:\my-project\brief.md"
```

执行过程：

1. 在 `<项目目录>/.gemini-task/<task_id>/` 下落盘 `brief.md`、`prompt.md`；
2. 后台无头 Chrome 打开 Gemini 新对话，写入提示词并发送（`prompt.md` 就是把任务书内联后的完整消息）；
3. 等待回答生成完（stop 按钮消失 + 文本稳定 / 新版前端 `data-turn-status="settled"` 双判据）；
4. 把回答 Markdown 写入 `result.md`，末尾补 `DONE`；stdout 最后一行打印 `result.md` 绝对路径。

常用参数：

| 参数 | 说明 |
|---|---|
| `--dir` | 项目目录（必填，派发/追问的目标目录） |
| `--brief` | 任务书文件（必填） |
| `--conv-id <id>` | 在已有对话里追问续做（`id` 取上一次结果里的 `conv_id`） |
| `--attach <文件>` | 随消息上传附件，可重复或分号分隔 |
| `--timeout <分钟>` | 等待回答的总超时，默认 15 |
| `--poll <秒>` | 轮询间隔，默认 1 |
| `--model <名称>` | 指定模型（实验性：尝试点开模型选择器按名称匹配，失败则沿用当前界面模型并打警告） |

其他子命令：

```powershell
python geminidock.py check          # 自检（加 --close 检查完关闭后台浏览器）
python geminidock.py login          # 登录
python geminidock.py status [--all] [--json]
python geminidock.py close          # 关闭后台浏览器
python geminidock.py version
```

## 4. 接入 MCP 宿主（Cursor / Claude Code / Codex / Antigravity）

宿主只需启动 `mcp_server.py`（stdio JSON-RPC，协议 `2024-11-05`）：

```json
{
  "mcpServers": {
    "geminidock-win": {
      "command": "python",
      "args": ["C:/path/to/geminidock-win/mcp_server.py"]
    }
  }
}
```

Codex（`config.toml`）与 AGENTS 片段见 `examples/`。暴露 3 个工具，参数与返回结构同原版：

| 工具 | 必填参数 | 说明 |
|---|---|---|
| `dispatch` | `dir`, `brief_text` | 新对话派发；可选 `timeout`/`timeout_min`、`model`、`background`、`wait_seconds` |
| `followup` | `conv_id`, `dir`, `text` | 在已有对话里追问；参数同上 |
| `status` | — | `all` 列出全部；`task_id` 查单个任务（带 `result.md` 正文） |

同步等待默认 145 秒（上限 165 秒），超时不杀进程，优雅返回 `{"status":"running", pid, task_id, conv_id, result_path, log_path}`，之后用 `status(task_id=...)` 回收；`background=true` 则 2.5 秒健康探测后立即返回。长任务等待期间同一连接的 `status` / `ping` 立即响应（工作线程池）。

## 5. 退出码

| 退出码 | 含义 |
|---|---|
| `0` | 成功，stdout 末行是 `result.md` 绝对路径 |
| `2` | 参数错误（目录/任务书/附件不存在等） |
| `11` | 浏览器不可用 / 未登录 / 页面异常 |
| `13` | 指定对话不存在（或本机会话已被新任务顶替） |
| `14` | 写入或发送提示词失败 |
| `124` | 超时（已生成的部分正文会落盘为 `result.md`，但不含 `DONE`） |
| `130` | 中断 |

## 6. 两种前端 & 会话 ID 说明（重要）

`gemini.google.com` 目前会按账号/实验分组下发两套前端，本工具都兼容：

| | 经典 Angular 前端 | 新版 React 前端 |
|---|---|---|
| 输入框 | `rich-textarea .ql-editor` | `[data-test-id="prompt-input"]` |
| 回答节点 | `<model-response>` | `[data-test-id="model-response"]`（带 `data-turn-status`） |
| 会话 URL | `/app/<conv_id>` | 始终是 `/app`，**不暴露会话 ID** |

因此 `conv_id` 有两种形态：

- **经典前端**：真实会话 ID（URL 里的那段），`followup` 会自动导航到 `/app/<conv_id>`；
- **新版前端**：本机会话句柄 `local-<task_id>`。`followup` 不导航，直接在当前标签页的对话上继续，并用「任务 ID：<原 task_id>」这段唯一文本校验确实还是同一个对话，不是就报错 13。

新版前端的限制：**同一时刻这个标签页只承载一个对话**，新派发会开新对话顶掉旧的（访客模式下尤其如此）。所以「追问」要在下一次 `dispatch` 之前做。

## 7. 中转/断线自愈

等待回答期间如果调试 WebSocket 被关闭（页面重载、渲染进程重启、前端换壳），驱动会自动重新附着到该标签页、重新注入页面脚本并继续轮询，不会重放任何发送动作；重载后若是同一对话，最终仍会正常回收回答。

## 8. 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `GEMINIDOCK_STATE_DIR` | `%LOCALAPPDATA%\GeminiDock-Win` | 状态目录（任务元数据、锁、日志、MCP 临时任务书） |
| `GEMINIDOCK_PROFILE_DIR` | `<状态目录>\chrome-profile` | 独立浏览器配置目录（登录态在此） |
| `GEMINIDOCK_PORT` | `18766` | Chrome 远程调试端口（仅 127.0.0.1） |
| `GEMINIDOCK_BROWSER` | 自动探测 | Chrome/Edge 可执行文件路径 |
| `GEMINIDOCK_HEADFUL` | `0` | 设为 `1` 用有头模式（排查用） |
| `GEMINIDOCK_BASE_URL` | `https://gemini.google.com` | 站点地址（自测 mock 用） |
| `GEMINIDOCK_BIN` | 同目录 `geminidock.py` | `mcp_server.py` 调用的 CLI 路径 |
| `GEMINIDOCK_DEBUG_STACK` | 空 | 设为 `1` 或文件路径：每 8 秒 dump 全部线程栈（排查卡住用） |

## 9. 已知限制

- Gemini 网页版不能读写本地磁盘：**任务书必须自包含**；要让它看别的文件，用 `--attach` 上传，或把内容写进 `brief.md`。
- 网页版没有"任务模式"的本地工具链（不能真帮你改仓库里的代码），它产出的是文本成果，由宿主（Cursor/Claude Code 等）拿着 `result.md` 去落地。官方 Windows 桌面应用（Electron）自 2026-12 起支持任务模式连接本机文件夹，但本项目 v1 未驱动它。
- 新版前端文本里的代码块已尽量还原为 ``` 围栏；偶发噪声（如个别按钮文案）可能残留。
- `--model` 依赖页面上的模型选择器，属于尽力而为。
- 依赖页面 DOM：站点改版可能导致选择器失效，此时先跑 `python geminidock.py check`，再调整 `gd_web.py` 里的 `_JS_LIB`。

## 10. 自测

```powershell
python tests/test_e2e.py
```

用本地 mock 页面（同时兼容两套 DOM 的简化版）+ 无头 Chrome 跑 36 项断言：派发、Markdown 代码块提取、附件上传、续聊、超时部分落盘、未登录、参数错误、MCP `initialize / tools/list / ping / dispatch / status / background`。

## 11. 文件清单

```
geminidock-win/
├─ geminidock.py       # CLI 入口：派发/追问/check/login/status/close
├─ gd_cdp.py           # 零依赖 CDP 客户端：浏览器启动复用、最小 WebSocket、会话
├─ gd_web.py           # Gemini 网页驱动：双前端选择器、输入发送、等待、提取、断线重连
├─ mcp_server.py       # stdio MCP 服务（dispatch / followup / status）
├─ geminidock.cmd      # 方便加入 PATH 的包装脚本
├─ examples/           # brief 模板、各宿主 MCP 配置、AGENTS 片段
├─ tests/              # mock 页面 + 端到端测试
├─ LICENSE             # MIT
└─ README.md
```

## 12. 致谢与许可

- 接口契约与设计思路来自 [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock)（MIT）：本仓库是面向 Windows 的独立重写，后端由 macOS `AXUIElement` + Gemini.app 换成了 CDP + Gemini 网页版。
- 本项目同样以 MIT 许可发布，详见 `LICENSE`。

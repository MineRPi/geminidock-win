# GeminiDock-Win

把 **Gemini** 变成零弹窗、可后台调用的 **CLI + MCP 子代理**，接口对齐 macOS 原版 [GeminiDock](https://github.com/hejingzhouai/geminidock)。

两种后端，同一套 CLI / MCP 契约（`--dir / --brief / --conv-id / --timeout`、`.gemini-task/<task_id>/result.md` + 末行 `DONE`、MCP 工具 `dispatch / followup / status`）：

| 后端 | 驱动对象 | 说明 |
|---|---|---|
| **native**（默认，装了桌面应用就用它） | 官方 Windows 版 **Gemini 桌面应用** `Gemini.exe`（Electron） | UI Automation（Windows 的 `AXUIElement` 等价物）读写应用界面，用你应用里已登录的账号；对应 `gd_native.py` |
| **web**（回退） | Chrome / Edge 里的 `gemini.google.com` | 零第三方依赖，内置最小 WebSocket + CDP 客户端；不依赖桌面应用、访客模式也能跑；对应 `gd_web.py` + `gd_cdp.py` |

强制切换：`--backend native|web`，或环境变量 `GEMINIDOCK_BACKEND=native|web`（默认 `auto`：装了 Gemini 桌面应用优先 native，否则 web）。

> **为什么 native 用的是 UIA 而不是 Electron 的 CDP？**
> `Gemini.exe` 启动时会主动检查命令行，一旦出现 `remote-debugging-port`、`remote-debugging-pipe`、`inspect*`、`no-sandbox`、`proxy-server` 等调试/注入类开关就拒绝启动并报错（见 `app.asar` 内 `src/main.js` 的开关黑名单）。所以 UIA 是唯一正道，这也和 macOS 原版用辅助功能 API（`AXUIElement`）驱动 `Gemini.app` 的思路一致。

---

## 1. 环境要求

| 项 | native 后端 | web 后端 |
|---|---|---|
| 系统 | Windows 10 / 11 | Windows 10 / 11 |
| Python | 3.9+（实测 3.13） | 3.9+（实测 3.13） |
| 依赖 | `comtypes`（首次自动 `pip install --target <状态目录>\pylibs`，不污染全局） | 无第三方依赖 |
| 前置 | 已安装并登录官方 Gemini 桌面应用（`%LOCALAPPDATA%\Google\Gemini\app-*\Gemini.exe`） | Chrome 或 Edge |

## 2. 第一次使用

```powershell
cd <geminidock-win 所在目录>

# 自检：两种后端状态都会报告（默认后端 / 应用版本 / 附着 / 已连接文件夹 / 网页可达性）
python geminidock.py check

# 登录（按默认后端执行）：
#   native → 在 Gemini 桌面应用窗口里登录 Google 账号，检测到输入框后自动继续
#   web    → 打开独立 Chrome 配置窗口登录（geminidock login --backend web）
python geminidock.py login
```

- native 后端用的是**你桌面应用里的登录态**，无需也不影响浏览器里的登录。
- web 的 `login` 使用独立配置目录 `%LOCALAPPDATA%\GeminiDock-Win\chrome-profile`，与你日常 Chrome 互不影响；不登录时访客模式也能跑（对话只留当前标签页）。

## 3. 派发任务（CLI）

先写一份任务书 `brief.md`（模板见 `examples/brief-template.md`），然后：

```powershell
python geminidock.py --dir "D:\my-project" --brief "D:\my-project\brief.md"
```

执行过程：

1. 在 `<项目目录>/.gemini-task/<task_id>/` 下落盘 `brief.md`、`prompt.md`；
2. 按后端把提示词（任务书内容内联）送进 Gemini 并发送：
   - native：在 Gemini 应用里点「发起新对话」→ 聚焦输入框键入 → 回车发送 → 等回答稳定 → 从 UIA 文本提取回答；
   - web：后台无头 Chrome 打开新对话 → CDP 写入并发送 → 等回答稳定（stop 消失 + 文本稳定 / `data-turn-status="settled"`）→ 提取回答；
3. 把回答写入 `result.md`，末尾补 `DONE`；stdout 最后一行打印 `result.md` 绝对路径。

常用参数：

| 参数 | 说明 |
|---|---|
| `--dir` | 项目目录（必填，派发/追问的目标目录） |
| `--brief` | 任务书文件（必填） |
| `--backend` | `native` / `web`；默认 `auto`（装桌面应用即 native） |
| `--conv-id <id>` | 在已有对话里追问续做（`id` 取上一次结果的 `conv_id`，见第 6 节） |
| `--attach <文件>` | 随消息上传附件（仅 web 后端；native 暂不支持，会打警告） |
| `--timeout <分钟>` | 等待回答的总超时，默认 15 |
| `--poll <秒>` | 轮询间隔，默认 1 |
| `--model <名称>` | 指定模型（仅 web 且实验性；native 暂不支持，会打警告） |

其他子命令：

```powershell
python geminidock.py check          # 自检（--backend native|web 可只看一边；--close 关闭后台浏览器）
python geminidock.py login          # 登录
python geminidock.py status [--all] [--json]
python geminidock.py close          # 关闭 web 后台浏览器（不会关你的 Gemini 桌面应用）
python geminidock.py version
```

### native 后端的界面行为（如实说明）

- **新建对话会切换应用里当前的对话**（应用没有「后台新开对话」的入口），你原来停在哪个对话不受影响，之后在左侧会话列表点回去即可。
- **键入提示词的那 1~3 秒窗口会被提到前台**（Windows 下向 Chromium/Electron 输入文字只能靠真实焦点 + `SendInput`；实测该应用对 UIA `ValuePattern.SetValue` 的响应不可靠）。发送后会立刻恢复：原本最小化就重新最小化，并尽量把焦点还给原来的前台窗口。**不需要移动鼠标，也不剪贴板**。
- **草稿保护**：输入框里有未发送草稿，或应用正在生成别的回答时，直接中止并报错，不会覆盖你的草稿或打断生成。
- 回答在后台轮询期间应用可以保持最小化，不影响读取。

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

后端由环境变量 `GEMINIDOCK_BACKEND` 决定（默认 auto，与 CLI 一致）。

同步等待默认 145 秒（上限 165 秒），超时不杀进程，优雅返回 `{"status":"running", pid, task_id, conv_id, result_path, log_path}`，之后用 `status(task_id=...)` 回收；`background=true` 则 2.5 秒健康探测后立即返回。长任务等待期间同一连接的 `status` / `ping` 立即响应（工作线程池）。

## 5. 退出码

| 退出码 | 含义 |
|---|---|
| `0` | 成功，stdout 末行是 `result.md` 绝对路径 |
| `2` | 参数错误（目录/任务书/附件不存在等） |
| `11` | 浏览器/桌面应用不可用、未登录、页面异常 |
| `13` | 指定对话不存在（或本机会话已被新任务顶替 / 与后端不匹配） |
| `14` | 写入或发送提示词失败 |
| `124` | 超时（已生成的部分正文会落盘为 `result.md`，但不含 `DONE`） |
| `130` | 中断 |

## 6. 会话 ID（`conv_id`）的三种形态

| 后端 / 前端 | `conv_id` 形态 | `followup` 如何续聊 |
|---|---|---|
| web · 经典 Angular 前端 | 真实会话 ID（URL `/app/<id>` 里的那段） | 自动导航到 `/app/<conv_id>` |
| web · 新版 React 前端 | `local-<task_id>` | 不导航，直接在当前标签页续聊，用「任务 ID：<原 task_id>」文本校验确实是同一对话 |
| native · Gemini 桌面应用 | `app-<task_id>` | 不切换对话，直接在当前应用对话里续聊，用「任务 ID：<原 task_id>」文本校验身份 |

注意：同一时刻 native 应用界面 / React 页面的当前标签页只承载一个对话，**新的 `dispatch` 会开新对话顶掉旧的** —— 追问要趁早，在下次派发之前做。校验不通过时报错 13，不会把问题发到错误的对话里。

## 7. 断线 / 界面变化自愈

- web：等待期间调试 WebSocket 被关闭（页面重载、渲染进程重启、前端换壳）会自动重新附着、重注入脚本并继续轮询，不重放任何发送动作。
- native：每次轮询重新查询 UIA 树与文档文本，不持有易失效的元素引用；控件按名称（「发起新对话」「发送」「停止回答」）重新查找。

## 8. 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `GEMINIDOCK_BACKEND` | `auto` | `auto` / `native` / `web` |
| `GEMINIDOCK_NATIVE_DISABLE` | 空 | 设为 `1` 让 auto 不走 native |
| `GEMINIDOCK_STATE_DIR` | `%LOCALAPPDATA%\GeminiDock-Win` | 状态目录（任务元数据、锁、日志、`pylibs`、web 配置） |
| `GEMINIDOCK_PROFILE_DIR` | `<状态目录>\chrome-profile` | web 后端独立浏览器配置目录 |
| `GEMINIDOCK_PORT` | `18766` | web 后端 Chrome 远程调试端口（仅 127.0.0.1） |
| `GEMINIDOCK_BROWSER` | 自动探测 | Chrome/Edge 可执行文件路径 |
| `GEMINIDOCK_HEADFUL` | `0` | 设为 `1` web 后端用有头模式（排查用） |
| `GEMINIDOCK_BASE_URL` | `https://gemini.google.com` | web 站点地址（自测 mock 用） |
| `GEMINIDOCK_BIN` | 同目录 `geminidock.py` | `mcp_server.py` 调用的 CLI 路径 |
| `GEMINIDOCK_DEBUG_STACK` | 空 | 设为 `1` 或文件路径：每 8 秒 dump 全部线程栈（排查卡住用） |

## 9. 已知限制

**native 后端（v1，对话模式）**

- 目前走的是应用的**普通对话模式**（新建对话 → 发任务书 → 取回答文本），**还没有驱动「任务模式 + 已连接文件夹」**：Gemini 桌面应用 2026-12 起支持在任务模式里连接本机文件夹并由它自己写文件，这条路线（含 `%LOCALAPPDATA%\Gemini\connected_folders.json` 里的会话池）是后续方向。
- 回答文本取自 Chromium 暴露的 UIA 文档文本（纯文本）：**代码块围栏会丢失**，代码行偶尔被 UIA 切成多行；`Python / 下载代码 / 复制代码` 这类代码块工具栏文案已过滤。
- 依赖应用的经典 Angular 界面文案（「发起新对话」「为 Gemini 输入提示」「发送」「停止回答」「Gemini 说」）；若应用换成新版 React 界面或改文案，需要更新 `gd_native.py`。先用 `python geminidock.py check --backend native` 确认。
- 不支持 `--attach` / `--model`（会警告并继续）。
- 首次使用需联网自动安装 `comtypes` 到状态目录 `pylibs`。

**web 后端**

- Gemini 网页版不能读写本地磁盘：**任务书必须自包含**；要让它看别的文件用 `--attach` 上传，或写进 `brief.md`。
- 新版前端代码块已尽量还原 ``` 围栏；偶发按钮文案残留。
- 依赖页面 DOM：站点改版可能导致选择器失效，调整 `gd_web.py` 里的 `_JS_LIB`。

## 10. 自测

```powershell
python tests/test_e2e.py
```

用本地 mock 页面（同时兼容两套 DOM）+ 无头 Chrome 跑 42 项断言：web 派发、Markdown 代码块提取、附件上传、续聊、超时部分落盘、未登录、参数错误、MCP `initialize / tools/list / ping / dispatch / status / background`，以及 native 后端的 UIA 文本提取单元测试（不需要 Gemini 应用）。native 真实链路已在装有 Gemini 桌面应用的 Windows 机器上人工验证（新建对话 / 键入发送 / 回答提取 / `app-<task_id>` 续聊）。

## 11. 文件清单

```
geminidock-win/
├─ geminidock.py       # CLI 入口：派发/追问/check/login/status/close；后端选择
├─ gd_native.py        # native 后端：Gemini.exe + UI Automation（读文档文本 / SendInput 键入 / 提取回答）
├─ gd_cdp.py           # web 后端：零依赖 CDP 客户端（浏览器启动复用、最小 WebSocket、会话）
├─ gd_web.py           # web 后端：Gemini 网页驱动（双前端选择器、输入发送、等待、提取、断线重连）
├─ mcp_server.py       # stdio MCP 服务（dispatch / followup / status）
├─ geminidock.cmd      # 方便加入 PATH 的包装脚本
├─ examples/           # brief 模板、各宿主 MCP 配置、AGENTS 片段
├─ tests/              # mock 页面 + 端到端测试
├─ LICENSE             # MIT
└─ README.md
```

## 12. 致谢与许可

- 接口契约与设计思路来自 [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock)（MIT）：本仓库是面向 Windows 的独立重写，macOS 的 `AXUIElement` + `Gemini.app` 对应为 Windows 的 UI Automation + `Gemini.exe`（native），并额外提供 Chrome CDP 驱动网页版（web）。
- 本项目同样以 MIT 许可发布，详见 `LICENSE`。

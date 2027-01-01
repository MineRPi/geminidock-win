# GeminiDock-Win

把 **Gemini** 变成可后台调用的 **CLI + MCP 子代理**，接口对齐 macOS 原版 [GeminiDock](https://github.com/hejingzhouai/geminidock)。

两种后端，同一套 CLI / MCP 契约（`--dir / --brief / --conv-id / --timeout`、`.gemini-task/<task_id>/result.md` + 末行 `DONE`、MCP 工具 `dispatch / followup / status`）：

| 后端 | 驱动对象 | 说明 |
|---|---|---|
| **native**（默认，装了桌面应用就用它） | 官方 Windows 版 **Gemini 桌面应用** `Gemini.exe`（Electron） | UI Automation（Windows 的 `AXUIElement` 等价物）。项目目录位于应用已连接的文件夹内时走 **任务模式 + 文件夹**：Gemini 自己读 `.gemini-task/<id>/brief.md`、自己读写项目文件、自己写 `result.md`（与 macOS 原版一致）；否则走 **对话模式**（任务书内联、宿主落盘 result.md）。支持 `--model` 在 自动 / Helium / Neon / Carbon 间切换 |
| **web**（回退） | Chrome / Edge 里的 `gemini.google.com` | 零第三方依赖，内置最小 WebSocket + CDP 客户端；不依赖桌面应用、访客模式也能跑 |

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

**要用「任务模式 + 文件夹」还需要**：在 Gemini 应用的任务模式里连接过至少一个本机文件夹（`%LOCALAPPDATA%\Gemini\connected_folders.json` 里有记录），并且 `--dir` 位于该文件夹之内。该功能有账号/地区门槛（18+ 个人 Google 账号；EEA／英国／瑞士／尼日利亚不可用）。没连接文件夹时 native 自动退回对话模式，不受此限制。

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

执行过程（native · 任务模式 + 文件夹，`--dir` 在已连接文件夹内时自动选用）：

1. 宿主建 `<项目目录>/.gemini-task/<task_id>/`，写入 `brief.md`、`prompt.md`；
2. 在 Gemini 应用里新建对话 → 切「任务」模式 → 在「文件夹」选择器里附加包含 `--dir` 的已连接文件夹；
3. 后台写入原版风格的开场指令（`读 .gemini-task/<task_id>/brief.md 照做（工作目录 …），分批写同目录 result.md，每做完一项追加，全部做完最后一行写 DONE`）并点击「发送」；
4. Gemini（Helium 任务模型）通过 GeminiConnector 自己读项目文件、自己写 `result.md`；宿主只监控文件，见到末行 `DONE` 即完成；
5. stdout 最后一行打印 `result.md` 绝对路径。**`result.md` 由 Gemini 写出，宿主不重写**。

执行过程（native · 对话模式，`--dir` 不在任何已连接文件夹内时）：

1. 新建对话（普通模式）→ 后台写入内联了任务书的提示词并点击「发送」；
2. 等回答稳定后从 UIA 文本提取回答 → 宿主写入 `result.md` + `DONE`。

执行过程（web）：后台无头 Chrome 打开 Gemini 新对话 → CDP 写入发送 → 等回答稳定 → 提取回答 → 宿主写 `result.md` + `DONE`。

常用参数：

| 参数 | 说明 |
|---|---|
| `--dir` | 项目目录（必填，派发/追问的目标目录） |
| `--brief` | 任务书文件（必填） |
| `--backend` | `native` / `web`；默认 `auto`（装桌面应用即 native） |
| `--native-mode` | native 后端模式：`auto`（默认：`--dir` 在已连接文件夹内→task，否则 chat）/ `task`（强制任务模式，不满足条件报错退出 2）/ `chat`（强制普通对话） |
| `--conv-id <id>` | 在已有任务/对话里追问续做（`id` 取上一次结果的 `conv_id`，见第 6 节） |
| `--attach <文件>` | 随消息上传附件（仅 web 后端；native 暂不支持，会打警告） |
| `--timeout <分钟>` | 等待的总超时，默认 15 |
| `--poll <秒>` | 轮询间隔，默认 1 |
| `--model <名称>` | 指定模型：native 支持 `自动` / `Helium` / `Neon` / `Carbon`（别名 `auto/自动/默认`、`helium/日常`、`neon/深入`、`carbon/代码`，大小写不敏感）；web 为实验性最佳努力 |
| `--conv-title <标题>` | 派发/追问完成后把当前侧栏对话重命名为该标题（≤28 字，失败只警告不影响结果），同时写入任务元数据 |
| `--steer-file <路径>` | 中途插话信号文件：运行期间向该文件写入非空文本，会停止当前生成并发送新指令（消费后删除文件） |
| `--quality-gate` | 交回自检：任务完成后机检 `result.md`（首行状态 / 五段式章节 / 验收文件 / 验证证据），不达标自动追问最多 2 轮，仍不达标降级为 `状态: partial`（也可用环境变量或任务书约定自动启用，见第 3 节） |
| `--line` / `--app-tag` | 记录到任务元数据的线名 / 4 位短编号（不改应用界面） |

其他子命令：

```powershell
python geminidock.py check                 # 自检（--backend native|web；--close 关闭后台浏览器）
python geminidock.py login                 # 登录
python geminidock.py status [--all] [--json]
python geminidock.py models                # 查看当前模型与可选模型（native：自动 / Helium / Neon / Carbon）
python geminidock.py read-model [--json]   # 只读当前模型档位（JSON：model_readable / model_tier）
python geminidock.py close                 # 关闭 web 后台浏览器（不会关你的 Gemini 桌面应用）
python geminidock.py version

# —— 对齐原版的目录 / 会话 / 诊断命令（Windows 语义见下） ——
python geminidock.py resolve-mount --dir "D:\my-project" [--json]   # 解析目录属于哪个已连接文件夹（exact/parent/unconnected）
python geminidock.py setup-roots [目录 ...]                          # 校验父目录是否已连接；不带参数则列出已连接目录
python geminidock.py connect-folder --dir "D:\my-projects"          # 已连接直接通过；未连接自动驱动应用「添加新文件夹」与系统选择文件夹对话框（失败回退手动步骤）
python geminidock.py dump                                           # 状态/最近任务/原生应用信息 JSON
python geminidock.py conv-health --conv-id <id> [--json]            # 检查 conv_id 是否可续聊；不健康退出 18
python geminidock.py conv-activity --conv-id <id>                   # 当前任务活动快照 JSON
python geminidock.py rename-conv --conv-id <id> --title <新标题>    # 重命名侧栏对话（≤28 字；依靠记录的原标题或作为最近任务定位）
python geminidock.py dismiss-backup-prompt                          # 无操作（Windows 应用无备份上限卡片），输出 JSON ok
python geminidock.py dismiss-maybe-sent [--dir <项目目录>] [--json]  # 清除 MAYBE_SENT 跨调用防重派拦截（省略 --dir 清全部）
python geminidock.py pool-status                                    # 单窗口模型无持久池：输出说明并退出 0
python geminidock.py pool-free --dir <项目目录> [--json]             # 目录已连接且当前无任务运行时 idle=1（单槽位语义）
python geminidock.py prepare-pool --dir <父目录> [--count N]         # 校验目录已连接并提示无需预建槽位（--count 忽略）
```

> **Windows 适配语义**：`pool-*` / `prepare-pool` 保留原版命令方便迁移，但 Windows 版是单窗口「每次派发新建对话」模型，不维护持久会话池；`connect-folder` 默认自动驱动应用内「任务 → 文件夹 → 添加新文件夹」与系统「选择文件夹」对话框（Alt+D 地址栏导航），自动失败时回退为手动授权步骤（退出码 13）；`--conv-title` / `rename-conv` 会真实修改应用左侧栏的对话标题（通过「更多选项 → 重命名」对话框，需要窗口短暂显示），`--line` / `--app-tag` 只写入任务元数据。

### 安装、卸载与宿主接入脚本

```powershell
python install.py [--dry-run] [--add-path] [--prefix <目录>]   # 生成 geminidock.cmd / gemini-app-run.cmd 包装器（可选加入用户 PATH）
python uninstall.py [--dry-run] [--all]                        # 删除包装器；--all 同时清理本工具写入的宿主 MCP 配置
python scripts/setup_agent.py --agent cursor|codex|claude|antigravity|all [--dry-run]
python scripts/doctor.py [--backend native|web|auto] [--skip-check]   # 环境体检（PASS/WARN/FAIL 汇总）
```

- `skills/gemini-app/SKILL.md` 为宿主 Agent 提供调用规范（与 `examples/AGENTS-snippet.md`、各宿主配置样例配套）。

### 模型切换（`--model`，native）

```powershell
python geminidock.py --dir "D:\my-project" --brief brief.md --model Neon
python geminidock.py models         # 先看可选：自动 / Helium / Neon / Carbon
```

- 对应界面上的「打开模式选择器，当前模式为“自动”」按钮：用 UIA `ExpandCollapsePattern.Expand()` 在后台展开菜单 → `SelectionItem.Select()` 选中目标 → 校验按钮文案变成 `当前模式为“X”` 并收起菜单。**不抢前台、不动鼠标、不依赖窗口在前台**（最小化也可）。
- 极少数 Expand 没弹出菜单的情况下才回退「窗口前置 + 真实点击」。
- 只切「模型」这 4 个单选项；对话模式菜单里额外的「思考等级」子菜单未支持。
- 切换发生在每次派发/追问发送之前；实际切到的模型写进任务元数据 `model_label` / `model_tier`（`status --json` 可见）。请求的名字不在菜单里或切换校验失败时按发送失败退出 14，**不会按旧模型误发**，并列出可选值。
- 若桌面处于**锁屏**状态，界面可能不刷新导致切换校验失败（会明确报错提示解锁后重试）。
- **Neon 较慢**：实测同一环境下默认模型 10–50 秒出结果，Neon 首次回答约 5–6 分钟（深度思考）；用默认 15 分钟超时即可，临时调小 `--timeout`（如 2 分钟）可能被截断。
- 未传 `--model` 时可设环境变量 `GEMINIDOCK_MODEL` 作为默认值。

### 上游 v1.5.0 同步加固（v0.11.0）

对齐原版 GeminiDock v1.5.0（9 个社区修复 PR）中适用于 Windows 的跨平台逻辑：

- **任务 ID 全局唯一**：`.gemini-task/<task_id>` 由 `YYYYMMDD-HHMMSS` 升级为 `YYYYMMDD-HHMMSS-<UUID>`，并行跨项目同秒派发不再碰撞。
- **MCP 边界与安全加固**：JSON-RPC 请求/`id`/`params`/`arguments` 严格校验（非对象请求 -32600、参数错误 -32602）；`timeout/timeout_min` 必须是大于 0 的有限数字，`wait_seconds` 必须是非负有限数字，布尔参数严格解析；`dir`/`conv_id`/`model` 拦截以 `-` 开头的选项注入；`status(task_id=...)` 校验 `tasks/` 目录边界防路径遍历/符号链接逃逸，重复 `task_id`/PID 时拒绝盲猜并列出冲突记录；后台任务清理 brief/日志临时文件，CLI 启动失败返回错误而非抛异常；`status` 轮询加 30s 超时。
- **交回自检正则修正**：只读取「验证」章节正文判断是否有数字/命令证据，不再把其它章节里的数字误当验证证据；同时支持列表式 `- 验证: ...` 写法。
- **锁与原子写**：任务元数据、自愈指标/健康状态统一用同目录唯一临时文件 + `os.replace` 原子落盘（失败清理残留）；`dispatch.lock` 写入唯一 token，释放时只删除自己持有的锁，避免误删其它任务重新获取的新锁。
- **参数与模型切换**：`--timeout` / `--poll` 拒绝 `NaN` / `Inf`；模型切换失败（含质量门追问切模型）统一退出 14 且不发送；元数据补充 `model_tier` / `model_readable`。
- **`pool-free` 字段对齐**：JSON / 文本补充 `reserved_count=0` / `unusable_count=0`（Windows 单窗口模型无常驻保留槽位）。
- **未移植（macOS / 外部扩展专属）**：`ax_helper.swift` / AX API / 锁屏唤醒与 IME 诊断、`install.sh` / `uninstall.sh` / `setup-*.sh`（swiftc SDK 回退与 macOS 目录保护）、Colab MCP Bridge、`desktop-commander` 网关；以及依赖多槽会话复用池的 `pool-status/pool-free` 精确槽位统计、续聊就绪等待（`GEMINI_APP_FOLLOWUP_READY_WAIT_SEC`）、新对话侧栏认领。Windows 单窗口/任务元数据模型下这些语义不适用或已由现有机制覆盖。

### 冷启动优化（v0.10.1）

- **剥离代理环境变量再启动**：`connect(launch=True)` / 自愈重启拉起 `Gemini.exe` 时不再继承当前进程的 `HTTP_PROXY / HTTPS_PROXY / ALL_PROXY / NO_PROXY`（含小写）。在 agent / MCP（如 WorkBuddy）环境里跑冷启动时，继承的本地代理会让 Gemini 应用访问 Google / 刷新 token 失败、窗口长时间空白（UIA 读不到输入框）；剥离后应用按系统代理正常加载（实测冷启动由 36s/失败 降到 9.4s 就绪）。
- **过滤启动画面**：冷启动最初会出现一个同 class/标题 `Gemini` 的启动小窗（约 540×184），旧 `find_main_window` 会误附着到它然后干等输入框直到超时。现在按窗口正常尺寸（`GetWindowPlacement` 正常位置 ≥ 420×260）过滤掉 splash，并优先取面积最大的主窗口。
- **窗口/进程查找全面提速**：`find_main_window` 不再每次调用 `tasklist`（约 320ms），改为枚举窗口 + `QueryFullProcessImageNameW` 校验进程；`_app_pids` 改用 Toolhelp 进程快照。实测 `find_main_window` 0.79ms（原 320ms）、`_app_pids` 13ms（原 289ms），冷启动轮询与日常调用都受益。
- **冷启动静默加载**：发现主窗口后立即压回最小化并归还被抢前台；先让最小化窗口静默加载（宽限期 6s）再贴底显示促 UIA 刷新（实测刚拉起 1s 内就贴底显示会导致页面长时间空白）；就绪后再等 1.2s 稳定，若 Electron 又自行显示窗口就再次压回最小化并还前台。冷启动就绪等待上限提高到 60s（网络慢时更稳）。
- **跳过重复新建对话**：冷启动后应用已在新对话零态时 `new_chat()` 直接返回，不再点「发起新对话」（省 ~1s，也避免该操作抢前台）。
- **自愈重启复用同一套逻辑**：`restart_gemini_app` 使用干净环境 + 快速窗口查找 + splash 过滤 + 最小化静默加载宽限期；实测重启总耗时 9.7s（原 26–27s），探活 2.2s，重启后窗口保持最小化、前台不变。

### 任务模式追问与 connect-folder 自动连接（v0.10.0）

- **任务模式追问原地续聊**：`--conv-id app-<task_id>` 追问任务模式任务时，优先在**同一对话**里继续：先按任务指纹确认当前/按标题切回的对话就是上一轮任务对话，确认仍在任务模式，必要时重新附加已连接文件夹，然后发送新一轮任务书（提示词写明「沿用本对话上下文」并指向上一轮 `result.md`）。任一条件不满足（切走了/会话被删/文件夹附不上）自动回退为「新开任务对话 + 上一轮 `result.md` 作为上下文」，不会失败；元数据记录 `followup_inplace: true/false`。
- **`connect-folder` 自动连接**：目标目录未连接时，自动切到新对话的任务模式 → 打开「文件夹」→ 点「添加新文件夹」→ 在系统「选择文件夹」对话框里用地址栏（Alt+D）导航到目标目录 → 点「选择文件夹」，并等待 `connected_folders.json` 出现该目录；成功后打印 `目录已连接 … (mode=exact, mount=…)`。任何一步失败都会关闭残留对话框并回退到原有手动授权步骤（退出码 13）。

### 长任务自愈、交回自检与防重派（v0.9.0）

**长任务自愈**（每次派发/追问开始前、持有派发锁时自动执行）：

- **健康指标**：`<状态目录>\native_metrics.jsonl` 记录每次附着/首读（probe）与发送（dispatch）的耗时、成功/超时；`app_health.json` 记录最近一次自动重启；`alerts.jsonl` 记录自愈事件。重启后旧指标不再计入慢判定。
- **慢/卡判定**：最近 5 次 probe 耗时中位数 > 15s，或连续 2 次发送超时/未确认 → 判定应用变慢/卡死。
- **故障重启**：命中慢/卡判定时，若输入框有未发送草稿先备份到 `draft-backups/`，然后重启 `Gemini.exe`（`WM_CLOSE` → 等待退出/超时兜底强杀 → 重新启动 → 探活 → 压回最小化、还原用户前台窗口）。两次自动重启至少间隔 30 分钟。
- **主动预防重启**：`Gemini.exe` 连续运行 ≥ 20 小时且当前无运行中任务、输入框无草稿时，在下次派发前自动重启一次（应用长时间运行后变慢的兜底）。重启后若应用自己恢复了上次会话的残留草稿，会备份到 `draft-backups/` 再清空，避免后续派发被草稿保护拦截。
- **等待期间的守护**：
  - 防休眠：长任务等待期间用 `SetThreadExecutionState(ES_SYSTEM_REQUIRED)` 阻止系统自动休眠（`GEMINIDOCK_NO_KEEP_AWAKE=1` 可关闭）；
  - 客户端关闭/崩溃：等待循环发现主窗口消失约 1.5s 内立即中止（退出码 11），**不会**在用户手动关闭后强行重新拉起；
  - 对话提前停顿：任务模式不在生成状态且 120s 内界面与 `result.md` 都没进展 → 自动续跑 1 次（新开任务对话指向同一任务目录与已有 `result.md`）；续跑后仍停顿 → 退出码 **16**；
  - 停在「需要注意」（等待人工确认卡片）超过 300s → 退出码 **17**；
  - 续聊时当前对话找不到任务标记（会话被删/切走/应用重启后失联）→ 退出码 **19**。
- 关闭/调参环境变量：`GEMINI_APP_RUN_DISABLE_AUTO_RESTART=1`（关闭自动重启）、`GEMINI_APP_RUN_ENABLE_AUTO_RESTART=1`（强制开启）、`GEMINI_APP_RESTART_COOLDOWN_SECS`（默认 1800）、`GEMINI_APP_MAX_UPTIME_SECS`（默认 72000）、`GEMINI_APP_SLOW_PROBE_MEDIAN_SEC`（默认 15）、`GEMINIDOCK_TASK_IDLE_STALL_SEC`（默认 120）、`GEMINI_APP_NEEDS_ATTENTION_FAIL_SECS` / `GEMINIDOCK_NEEDS_ATTENTION_SEC`（默认 300）。

**交回自检 `--quality-gate`**：

- 启用方式（任一）：传 `--quality-gate`；或设 `GEMINI_APP_QUALITY_GATE=1`（`=0` 强制关闭）；或任务书里出现约定文字 `状态: ok|partial|blocked`（自动启用）。
- 机检 4 项：① 首行是 `状态: ok|partial|blocked`；② 含五段式章节 `结果 / 改动 / 验证 / 没做完 / 要我接手`；③ 任务书「`## 怎么算过` / `## 验收标准` / `## 验收`」里用反引号点名的文件真实存在（跳过 `brief.md` / `result.md`）；④ 验收段提到测试/通过时，「验证」段必须有具体数字或命令证据。
- 不达标时去掉 `result.md` 末行 `DONE` → 自动追问（最多 2 轮）：任务模式走新任务对话更新 `.gemini-task/<id>/result.md`；对话模式在同一对话要求重发完整五段式回答。仍不达标 → 首行降级为 `状态: partial` 并追加 `[自动自检降级]` 说明 + `DONE`，任务仍算完成（退出 0），元数据 `quality_gate / quality_passed / quality_rounds / quality_downgraded / quality_issues`。
- 仅 native 后端支持（web 后端会提示并忽略）。任务书写法示例：

```markdown
写完后把结果写入交回格式，首行必须是 状态: ok|partial|blocked，并包含以下章节：
## 结果
## 改动
## 验证
## 没做完
## 要我接手

## 怎么算过
- `out/report.txt` 存在
- 运行 `python -m pytest` 通过（验证段给出通过数量）
```

**`MAYBE_SENT` 跨调用防重派**：某目录上一次派发/追问已经点击发送但未确认送达（`MAYBE_SENT`）时，会在 `<状态目录>\maybe-sent\` 落下拦截标记；之后对**同一目录**的 `run` 会直接以退出码 14 拒绝，避免把同一任务发给多个对话。确认应用里是否已收到该任务后，用 `python geminidock.py dismiss-maybe-sent --dir <目录>`（或 `--json`）清除拦截；若发现原任务其实已完成，也会自动解除。

### native 后端的界面行为（如实说明）

- **零弹窗纯后台（默认）**：全程不把窗口切到前台、不激活、不抢焦点，不移动真实鼠标、不占用剪贴板。
  - 若应用原本最小化，会在操作期间用 `SW_SHOWNOACTIVATE` + `SetWindowPos(HWND_BOTTOM)` 把窗口**贴到底层 z 序显示**（不开新窗口、不置顶、不遮挡你的任何窗口，只为让 Chromium 继续渲染并刷新 UIA 无障碍树）；操作结束后还原最小化。
  - 输入提示词：UIA `ValuePattern.SetValue`（Chromium 异步生效，轮询回读校验；2400 字的长提示词约 15 秒，短提示词 <1 秒）；发送：UIA `Invoke` 点界面上的「发送」按钮。
  - 切换「任务 / 对话」用 `TogglePattern`，选模型用 `ExpandCollapse + SelectionItem`，附加文件夹与弹出菜单用 `PostMessage` 投递后台鼠标消息（不动真实光标）。
  - 极少数操作（如「发起新对话」）会让应用把前台抢过去，检测到后**立即把前台还给原窗口**。
  - **边界**：贴底显示的那几秒钟，如果你的桌面在窗口区域完全无遮挡（所有窗口都最小化了），可能会在桌面最底层看到 Gemini 窗口；它不激活、不置顶、不挡其它窗口，也不会在任务栏闪现新按钮。
  - 只有后台通道没走通时（例如应用改版导致 `SetValue` / 找不到「发送」按钮 / 菜单不弹出）才自动回退旧的前台方案；也可用环境变量 `GEMINIDOCK_NATIVE_FOREGROUND=1` 强制旧行为（窗口短暂前置 + `SendInput` 键入 + 真实鼠标点击）。
- **新建对话会切换应用里当前的对话**（应用没有「后台新开对话」的入口），你原来停在哪个对话不受影响，之后在左侧会话列表点回去即可。
- **草稿保护与备份**：输入框里有未发送草稿，或应用正在生成别的回答时，直接中止并报错；中止前会把草稿备份到 `<状态目录>\draft-backups\draft-backup-*.txt`（尽量 `0600`），不会覆盖草稿或打断生成。
- **多账号隔离**：读取 `account_config` 当前激活账号（可用 `GEMINI_APP_RUN_USER_ALIAS` 覆盖），只使用该账号在 `connected_folders.json` 中登记的已连接目录；`resolve-mount` / 派发 / 任务书路径提示一律按此解析。
- **回答等待期间**应用窗口保持贴底显示状态但始终不抢前台；拿到回答（或超时/出错）后自动恢复：原本最小化就重新最小化，本来可见就不动它，前台被抢则还给原窗口。
- 重命名对话（`--conv-title` / `rename-conv`）走右上角「对话操作菜单 → 重命名」对话框，同样全程后台。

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
| `dispatch` | `dir`, `brief_text` | 新任务派发；可选 `timeout`/`timeout_min`、`model`、`background`、`wait_seconds` |
| `followup` | `conv_id`, `dir`, `text` | 追问续做；参数同上 |
| `status` | — | `all` 列出全部；`task_id` 查单个任务（带 `result.md` 正文） |

后端与 native 模式由环境变量 `GEMINIDOCK_BACKEND` / `GEMINIDOCK_NATIVE_MODE` 决定（默认 auto，与 CLI 一致）。

同步等待默认 145 秒（上限 165 秒），超时不杀进程，优雅返回 `{"status":"running", pid, task_id, conv_id, result_path, log_path}`，之后用 `status(task_id=...)` 回收；`background=true` 则 2.5 秒健康探测后立即返回。长任务等待期间同一连接的 `status` / `ping` 立即响应（工作线程池）。

## 5. 退出码

| 退出码 | 含义 |
|---|---|
| `0` | 成功，stdout 末行是 `result.md` 绝对路径 |
| `2` | 参数错误（目录/任务书/附件不存在、`--native-mode task` 但目录不在已连接文件夹内等） |
| `11` | 浏览器/桌面应用不可用、未登录、页面异常；native 等待期间检测到 Gemini 应用被关闭或崩溃（主窗口消失）也以 11 立即中止（不强行重新拉起） |
| `12` | 会话或任务模式准备失败（无法新建对话 / 切换任务模式 / 附加文件夹） |
| `13` | 指定对话不存在（或与后端不匹配）/ 目录未连接（resolve-mount 以外的命令） |
| `14` | 写入或发送提示词失败；若错误信息含 `MAYBE_SENT`，表示已点击发送但未确认送达，任务元数据会标记 `maybe_sent: true`，且同目录后续派发会被拦截（用 `dismiss-maybe-sent` 清除）；请先检查应用当前对话，不要直接重派 |
| `16` | 任务模式对话提前停顿（不在生成且 120s 无任何进展），自动续跑 1 次后仍未出现 `DONE`（与总超时 124 区分）；先读已生成的 `result.md` 再重派/追问 |
| `17` | 对话停在「需要注意」（等待人工确认）超过 300s 自动交回；检查应用里是否有未确认的卡片 |
| `18` | `conv-health` / `conv-activity` 判断会话不健康（仍在运行 / 失败 / 找不到） |
| `19` | 续聊目标会话失联（当前对话找不到任务标记，可能切走对话/会话被删/应用重启后未恢复）；请重新 dispatch |
| `124` | 超时（已生成的部分正文 / Gemini 已写的部分 `result.md` 保留，不含 `DONE`） |
| `130` | 中断 |

## 6. 会话 ID（`conv_id`）的三种形态

| 后端 / 前端 | `conv_id` 形态 | `followup` 如何续做 |
|---|---|---|
| web · 经典 Angular 前端 | 真实会话 ID（URL `/app/<id>` 里的那段） | 自动导航到 `/app/<conv_id>` 续聊 |
| web · 新版 React 前端 | `local-<task_id>` | 不导航，直接在当前标签页续聊，用「任务 ID：<原 task_id>」文本校验 |
| native · Gemini 桌面应用 | `app-<task_id>` | 对话模式：在当前应用对话里续聊并校验「任务 ID：<原 task_id>」；**任务模式**：见下 |

**任务模式下的追问**：一个任务跑完后，应用会断开该任务会话与本地连接器的会话（`Conversation removed`），在原会话里再发消息 Gemini 调不动文件夹工具（实测会回复 permission_denied）。所以 `app-<task_id>` 的任务模式 `followup` 会**新开一个任务对话（重新挂载文件夹）**，并把提示词指向上一轮任务目录的 `result.md`（例如 `.gemini-task/<原 task_id>/result.md`）作为上下文 —— 上下文在磁盘上，不会断。每次派发/追问都会新开一个任务对话，也避免了新派发顶掉旧对话的问题。

## 7. 断线 / 界面变化自愈

- web：等待期间调试 WebSocket 被关闭（页面重载、渲染进程重启、前端换壳）会自动重新附着、重注入脚本并继续轮询，不重放任何发送动作。
- native：每次轮询重新查询 UIA 树与文档文本，不持有易失效的元素引用；控件按名称重新查找。

## 8. 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `GEMINIDOCK_BACKEND` | `auto` | `auto` / `native` / `web` |
| `GEMINIDOCK_NATIVE_MODE` | `auto` | native 模式：`auto` / `task` / `chat`（同 `--native-mode`） |
| `GEMINIDOCK_NATIVE_DISABLE` | 空 | 设为 `1` 让 auto 不走 native |
| `GEMINIDOCK_NATIVE_FOREGROUND` | 空 | 设为 `1` 关闭零弹窗纯后台通道，强制旧行为（窗口短暂前置 + `SendInput` 键入 + 真实鼠标点击） |
| `GEMINIDOCK_MODEL` | 空 | native 未传 `--model` 时的默认模型（自动 / Helium / Neon / Carbon 或别名）；兼容原版别名 `GEMINI_APP_DEFAULT_MODEL` |
| `GEMINI_APP_RUN_USER_ALIAS` / `GEMINIDOCK_USER_ALIAS` | 自动读 `account_config` | 显式指定 Gemini 应用账号别名（如 `user2`），严格按该账号的已连接目录隔离；`account_config` 不可读且未指定时回退全部账号 |
| `GEMINI_APP_RUN_BIN` | 同目录 `geminidock.py` | `mcp_server.py` 调用的 CLI 路径（兼容原版变量名，`GEMINIDOCK_BIN` 优先） |
| `GEMINIDOCK_STATE_DIR` | `%LOCALAPPDATA%\GeminiDock-Win` | 状态目录（任务元数据、锁、日志、`pylibs`、web 配置）；兼容原版别名 `GEMINI_APP_RUN_STATE_DIR` |
| `GEMINIDOCK_PROFILE_DIR` | `<状态目录>\chrome-profile` | web 后端独立浏览器配置目录 |
| `GEMINIDOCK_PORT` | `18766` | web 后端 Chrome 远程调试端口（仅 127.0.0.1） |
| `GEMINIDOCK_BROWSER` | 自动探测 | Chrome/Edge 可执行文件路径 |
| `GEMINIDOCK_HEADFUL` | `0` | 设为 `1` web 后端用有头模式（排查用） |
| `GEMINIDOCK_BASE_URL` | `https://gemini.google.com` | web 站点地址（自测 mock 用） |
| `GEMINIDOCK_BIN` | 同目录 `geminidock.py` | `mcp_server.py` 调用的 CLI 路径 |
| `GEMINIDOCK_DEBUG_STACK` | 空 | 设为 `1` 或文件路径：每 8 秒 dump 全部线程栈（排查卡住用） |
| `GEMINI_APP_QUALITY_GATE` / `GEMINIDOCK_QUALITY_GATE` | 空 | 交回自检开关：`1` 启用、`0` 强制关闭（覆盖任务书约定）；也可直接传 `--quality-gate` |
| `GEMINI_APP_RUN_DISABLE_AUTO_RESTART` | 空 | 设为 `1` 关闭长任务自愈的自动重启（慢判定/20h 主动预防都不再触发） |
| `GEMINI_APP_RUN_ENABLE_AUTO_RESTART` | 空 | 设为 `1` 强制开启自动重启 |
| `GEMINI_APP_RESTART_COOLDOWN_SECS` | `1800` | 两次自动重启的最小间隔（秒） |
| `GEMINI_APP_MAX_UPTIME_SECS` | `72000` | 主动预防重启的运行时长阈值（秒，默认 20h） |
| `GEMINI_APP_SLOW_PROBE_MEDIAN_SEC` | `15` | 慢判定阈值：最近 5 次附着/首读耗时中位数超过即判慢（秒） |
| `GEMINIDOCK_TASK_IDLE_STALL_SEC` | `120` | 任务模式「对话提前停顿」判定（秒，无进展且不在生成）；触发后自动续跑 1 次，再停顿退出 16 |
| `GEMINI_APP_NEEDS_ATTENTION_FAIL_SECS` / `GEMINIDOCK_NEEDS_ATTENTION_SEC` | `300` | 「需要注意」（等人工确认）持续多少秒后退出 17 |
| `GEMINIDOCK_NO_KEEP_AWAKE` | 空 | 设为 `1` 关闭长任务等待期间的防休眠（默认用 `SetThreadExecutionState` 阻止系统休眠） |

## 9. 已知限制

**native 后端**

- 任务模式 + 文件夹：`--dir` 必须位于应用已连接的文件夹之内；否则自动用对话模式（任务书内联、回答为纯文本，代码围栏会丢失、个别代码行可能被 UIA 切成两行）。
- 任务模式每次派发/追问都**新开一个任务对话**（对话模式追问才是原地续聊）。
- 任务模式里如果 Gemini 反问澄清而不是直接干活，`result.md` 不会出现，最终超时（退出 124）—— 任务书写清楚、别留歧义。
- 依赖应用的经典 Angular 界面文案（「发起新对话」「任务」「文件夹」「描述任务」「为 Gemini 输入提示」「发送」「停止回答」「Gemini 说」）；若应用换成新版 React 界面或改文案，需要更新 `gd_native.py`。先用 `python geminidock.py check --backend native` 确认。
- 零弹窗纯后台依赖 UIA `ValuePattern.SetValue` / `Invoke` / `PostMessage` 后台点击；某一步不响应时会自动回退旧的前台方案（行为同 v0.7：窗口短暂前置、真实鼠标点击）。若频繁回退，可设 `GEMINIDOCK_NATIVE_FOREGROUND=1` 固定旧行为并附日志排查。
- 不支持 `--attach`（会警告并继续）。`--model` 支持 自动 / Helium / Neon / Carbon，见第 3 节「模型切换」；对话模式的「思考等级」子菜单未支持。
- 原版高级能力中暂未实现：`pool` 多槽并发复用（Windows 单窗口模型，当前为单槽就绪语义）、可选 Colab GPU / `desktop-commander` 扩展。长任务自愈（v0.9.0）在派发/追问开始前执行重启判断；任务进行中若应用被关闭/崩溃会立即中止（不强行拉起），不会中断当前任务做盘中重启。
- 自动重启会重新启动 `Gemini.exe`：新窗口会短暂出现并压回最小化，随后把被抢的前台还给原窗口；若应用重启后恢复了上次会话的残留草稿，会先备份到 `draft-backups/` 再清空。
- 长任务自愈的「需要注意」（退出 17）为启发式检测（按钮/文案含 允许/拒绝/需要注意 等），界面大改后可能需要调整 `_detect_needs_attention`。
- 首次使用需联网自动安装 `comtypes` 到状态目录 `pylibs`。
- 任务模式的「添加新文件夹」会弹系统文件夹选择框，本工具不自动处理 —— 请先在应用里手动连接一次文件夹。

**web 后端**

- Gemini 网页版不能读写本地磁盘：**任务书必须自包含**；要让它看别的文件用 `--attach` 上传，或写进 `brief.md`。
- 新版前端代码块已尽量还原 ``` 围栏；偶发按钮文案残留。
- 依赖页面 DOM：站点改版可能导致选择器失效，调整 `gd_web.py` 里的 `_JS_LIB`。

## 10. 自测

```powershell
python tests/test_e2e.py
```

用本地 mock 页面（同时兼容两套 DOM）+ 无头 Chrome 跑 104 项断言：web 派发、Markdown 代码块提取、附件上传、续聊、超时部分落盘、未登录、参数错误（含 `NaN`/`Inf`）、MCP `initialize / tools/list / ping / dispatch / status / background` 与参数校验/路径遍历/重复任务标识拒绝、任务 ID UUID 格式与同秒唯一性，以及 native 的 UIA 文本提取 / 任务模式（含原地续聊/新开对话两种）提示词构造 / 模型别名与单选名字解析 / 账号隔离与 `resolve-mount` / 草稿备份 / 新子命令与 `--steer-file` 消费 / 质量门机检（含验证段精确解析、列表式验证）与降级 / 原子写无残留 / 自愈慢判定与开关 / `MAYBE_SENT` 跨调用防重派 / 退出码 16·17·19 单元测试（不需要 Gemini 应用）。native 真实链路（对话模式派发/追问、任务模式 + 已连接文件夹派发/追问、Gemini 自行写出 `result.md`、零弹窗纯后台、`--quality-gate` 自动追问通过、自愈重启）已在装有 Gemini 桌面应用的 Windows 机器上人工验证；v0.11.0 为跨平台加固同步，离线回归全部通过，未改动真机交互路径。

## 11. 文件清单

```
geminidock-win/
├─ geminidock.py       # CLI 入口：派发/追问/check/login/status/close；后端与 native 模式选择
├─ gd_native.py        # native 后端：Gemini.exe + UI Automation（对话模式 / 任务模式+文件夹 / 零弹窗纯后台）
├─ gd_heal.py          # 长任务自愈：健康指标、慢/卡判定、Gemini.exe 自动重启、防休眠
├─ gd_quality.py       # 交回自检（--quality-gate）：result.md 机检、追问词与 partial 降级
├─ gd_cdp.py           # web 后端：零依赖 CDP 客户端（浏览器启动复用、最小 WebSocket、会话）
├─ gd_web.py           # web 后端：Gemini 网页驱动（双前端选择器、输入发送、等待、提取、断线重连）
├─ mcp_server.py       # stdio MCP 服务（dispatch / followup / status）
├─ geminidock.cmd      # 方便加入 PATH 的包装脚本
├─ install.py / uninstall.py   # 安装 / 卸载（生成与清理 geminidock.cmd、gemini-app-run.cmd，可选清理宿主配置）
├─ scripts/
│  ├─ setup_agent.py   # 写入 Cursor / Codex / Claude Code / Antigravity 的 MCP 配置（--dry-run）
│  └─ doctor.py        # 环境体检（PASS/WARN/FAIL 汇总）
├─ skills/gemini-app/SKILL.md  # 宿主 Agent 调用规范
├─ examples/           # brief 模板、各宿主 MCP 配置、AGENTS 片段
├─ tests/              # mock 页面 + 端到端测试
├─ LICENSE             # MIT
└─ README.md
```

## 12. 致谢与许可

- 接口契约与设计思路来自 [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock)（MIT）：本仓库是面向 Windows 的独立重写，macOS 的 `AXUIElement` + `Gemini.app` 对应为 Windows 的 UI Automation + `Gemini.exe`（native，含任务模式与已连接文件夹），并额外提供 Chrome CDP 驱动网页版（web）。
- 本项目同样以 MIT 许可发布，详见 `LICENSE`。

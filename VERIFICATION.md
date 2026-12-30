# 覆盖验证报告：Windows 版 vs 原版 GeminiDock v1.4.0

- 验证日期：2026-12-30（v0.8.0 更新；v0.7.0 为 2026-12-29）
- 被检对象：`geminidock-win` v0.8.0（已提交见 git 记录；v0.7.0 为 `4aa7a3b`）
- 对照基准：`hejingzhouai/geminidock` `main`（README / docs/reference / CHANGELOG / skills / MAIN-USE / AGENTS-snippet / CLI 与 MCP 源码）

## 一、总体结论

**核心子代理链路全部覆盖并实测通过；零弹窗纯后台已落地（不再计入未覆盖）；仅剩 2 项未覆盖（长任务自愈、可选扩展）。**

- **核心链路（已全部实测）**：CLI / MCP 三工具、`.gemini-task/<id>/result.md` + 末行 `DONE`、native 任务模式 + 已连接文件夹（Gemini 自己读 `brief.md`、**实际修改 `calc.py`、新建 `verify_out.txt`、执行 `python` 命令并输出 `5`**、自己写 `result.md`）、native 对话模式、模型切换、追问续做、MCP 异步 `running` / `status` / 并发 `ping`。
- **v0.6.0 新补齐**：`resolve-mount`、`setup-roots`、`connect-folder`、`read-model`、`dump`、`conv-health`、`conv-activity`、`dismiss-backup-prompt`、`pool-status` / `pool-free` / `prepare-pool`（单槽兼容语义）、多账号严格隔离、原版环境变量别名、草稿备份、退出码 `12` / `18`、`install.py` / `uninstall.py`、`scripts/setup_agent.py`、`scripts/doctor.py`、`skills/gemini-app/SKILL.md`。
- **v0.7.0 新补齐**：侧栏对话真实重命名（`--conv-title` 与新增 `rename-conv`，经「更多选项 → 重命名」对话框写入并校验）、`--steer-file` 中途插话（自动处理「要取消生成回答吗？」确认弹窗，停止当前生成并在同一对话发送新指令）、`MAYBE_SENT`（按下回车未确认时不再重新键入，错误信息带 `MAYBE_SENT` 且任务元数据 `maybe_sent: true`）。
- **v0.8.0 新补齐（零弹窗纯后台）**：窗口用 `SW_SHOWNOACTIVATE` + `SetWindowPos(HWND_BOTTOM)` **贴到 z 序最底层显示**（不激活、不抢前台、不遮挡其它窗口），Chromium 继续渲染并持续刷新 UIA 树；提示词走 UIA `ValuePattern.SetValue`（异步，轮询回读校验）+ `Invoke`「发送」按钮；切换任务模式用 `TogglePattern`；附加文件夹 / 菜单用 `PostMessage` 后台点击；重命名走右上角「对话操作菜单 → 重命名」对话框；被抢的前台立刻归还用户原窗口，结束恢复最小化。后台通道走不通时自动回退 v0.7.0 的前台方案（`GEMINIDOCK_NATIVE_FOREGROUND=1` 可强制旧行为）。
- **仍无法/未覆盖（2 项）**：长任务自愈重启、可选 Colab GPU / desktop-commander 扩展。
- **部分覆盖（7 项）**：任务模式追问（新任务对话 + 上轮 `result.md`）、会话复用池（单槽语义）、四重防串话（无侧栏池校验）、`--quality-gate` 质量门（`--steer-file` 已实现）、`MAYBE_SENT` 跨调用防重派（单次运行内已不重发并留标记）、退出码细分（缺 16/17/19 等）、`connect-folder`（不自动操作系统对话框）。

覆盖统计（按原版能力 26 项，另 1 项为 Windows 版额外能力）：
**✅ 17 项 · ⚠️ 7 项 · ❌ 2 项**（v0.5.2 时为 10 / 6 / 10 → v0.6.0 15 / 7 / 4 → v0.7.0 16 / 7 / 3 → v0.8.0 17 / 7 / 2）。

---

## 二、逐项对照表

图例：✅ 已覆盖并验证；⚠️ 部分覆盖或行为不同；❌ 未覆盖。

### A. 核心派发与 MCP（原版主线）

| # | 能力 | 原版 | Windows 版现状 | 判定 |
|---|---|---|---|---|
| 1 | CLI 主流程 `--dir/--brief/--timeout/--poll` | `gemini-app-run` | 同名参数；额外 `--backend/--native-mode/--attach`；也接受 `--conv-title/--line/--app-tag/--count/--allow-folder-menu/--allow-open-panel` | ✅ |
| 2 | `result.md` 契约（任务目录、末行 `DONE`、stdout 末行路径） | 一致 | 一致，mock + 真实任务验证 | ✅ |
| 3 | native 任务模式 + 已连接文件夹 | `AXUIElement` + `Gemini.app` | UIA + Windows `Gemini.exe` 1.29.3；17:49 实测 55s：改 `calc.py` 的 `add()` 为 `a+b`、新建 `verify_out.txt`、执行 `python` 命令输出 `5`、写 `result.md`（末行 `DONE`） | ✅ |
| 4 | native 对话模式 | 原版无（仅任务模式） | 支持：任务书内联、UIA 提取回答后宿主写 `result.md`；`--model neon` 派发 190s 成功 | ✅ |
| 5 | 同会话追问 `--conv-id` | 原任务对话里续聊 | 对话模式同对话续聊（文本指纹校验）；**任务模式**改为新开任务对话并指向上轮 `result.md`（应用完成后会断开该会话文件夹连接） | ⚠️ |
| 6 | MCP 工具 `dispatch/followup/status` 及参数、返回结构 | `mcp_server.py` | 三工具名、必填项、返回字段对齐；native stdio 实测：`dispatch(wait_seconds=2)` 2.1s 返回 `running`，运行中 `ping`/`status` 0.00s，轮询到 `completed`，`mcp_out.txt=MCP_NATIVE_OK` | ✅ |
| 7 | MCP 并发非阻塞 / `background` / `timeout_min` / 超时转 `running` | 工作线程池 | 已实现，mock 断言覆盖 | ✅ |
| 8 | 模型切换 `--model` / MCP `model` / 默认模型 | 菜单栏 Next Model | UIA 展开「模式选择器」→ `SelectionItem.Select()`；`自动 → Neon` 派发成功、`model_label=Neon`；任务模式只有 Helium/Neon/Carbon（无自动）；对话模式「思考等级」子菜单未支持 | ✅（有差异） |
| 9 | 状态观测 `status [--all] [--json]` / `check` / `version` | 有，另有更多 | `status` 运行中/历史/JSON；`check` 双后端；额外 `models` / `login` / `close` | ✅ |
| 10 | 模型档位读取 `read-model` | JSON `model_readable/model_tier` | 已新增同名子命令（native 返回当前模型；web 返回 `model_readable=false` 退出 1） | ✅ |
| 11 | 仅用官方辅助接口，不抓包/不反代/不取 Cookie | `AXUIElement` | Windows UI Automation；web 回退为 Chrome CDP 驱动公开网页（可选） | ✅ |

### B. 原版工程化与健壮性

| # | 能力 | 原版 | Windows 版现状 | 判定 |
|---|---|---|---|---|
| 12 | 零弹窗 / 纯后台 / 不抢前台 / 不动键鼠剪贴板 | 会话池 + `AXValue`，完全后台 | **v0.8.0 已实现并实测**：默认全程不前置、不激活、不抢焦点、不移动真实鼠标、不占剪贴板。最小化窗口临时 `SW_SHOWNOACTIVATE` + `SetWindowPos(HWND_BOTTOM)` 贴底显示（不遮挡其它窗口、不置顶），让 Chromium 继续渲染刷新 UIA；输入用 `ValuePattern.SetValue`（轮询回读校验）+ `Invoke`「发送」；任务模式 `TogglePattern`；附加文件夹 / 弹出菜单用 `PostMessage` 后台点击；重命名走「对话操作菜单 → 重命名」对话框。被抢的前台立即还原用户原窗口，结束恢复原最小化状态。唯一可见性边界：贴底期间若桌面在该区域完全无遮挡，可能在桌面最底层看到应用窗口（不是弹窗、不抢焦点）。后台通道不响应时自动回退旧的前台方案；`GEMINIDOCK_NATIVE_FOREGROUND=1` 可强制旧行为 | ✅ |
| 13 | 会话复用池 / `prepare-pool` / `pool-status` / `pool-free` | 多槽复用 `conv_pool.json` | 三命令已提供，但 Windows 为单窗口每次新建对话模型，语义降为**单槽就绪检查**（`pool-free` 看目录已连接且无运行中任务；`prepare-pool` 只校验目录）；无持久多槽复用 | ⚠️ |
| 14 | 四重防串话（锁绑定 PID / 侧栏忙碌 / 挂载校验 / 任务 ID 隔离） | 完整 | `dispatch.lock` + 忙碌/草稿保护 + 文本指纹校验 + 新对话隔离声明 + 多账号挂载隔离；**无侧栏会话池校验** | ⚠️ |
| 15 | 草稿保护与备份 | 检测草稿；强制重启前 `0600` 备份 | 检测草稿直接中止并**自动备份到 `<状态目录>\draft-backups\draft-backup-*.txt`**（尽量 `0600`）；无重启流程所以不发生重启前备份 | ✅ |
| 16 | 防重复发送 `MAYBE_SENT` | 发送未确认标 `MAYBE_SENT` 不重派 | 送达判据为「对话文本变长」+ 25s 探测；**按下回车但未确认后不再重新键入**（避免重复发送），错误信息含 `MAYBE_SENT`，任务元数据 `maybe_sent: true`；仍无跨进程/跨调用的防重派拦截；应用网络故障时可能先显示「正在输入」约 2 分钟才退回草稿 | ⚠️ |
| 17 | 长任务自愈（20h 重启、崩溃重启、客户端关闭即中止、保持唤醒） | 有 | 无自动重启/看门狗 | ❌ |
| 18 | `--steer-file` 中途插话、`--quality-gate` 自检追问 | 有 | **`--steer-file` 已实现并实测**：运行期间写入非空信号文件 → 消费删除 → 停止当前生成（处理「要取消生成回答吗？」确认框）→ 在同一对话发送新指令；`--quality-gate` 未实现 | ⚠️ |
| 19 | `--conv-title` / `--line` / `--app-tag` / `rename-conv` | 侧栏标题与元数据 | `--conv-title` 任务完成后**真实重命名**对话（v0.8.0 起走右上角「对话操作菜单 → 重命名」对话框、全程后台；实测 `GDWin 后台派发测试`）；`rename-conv` 用记录的原标题或最近任务定位并改名；`--line` / `--app-tag` 仅写入元数据 | ✅ |
| 20 | 多账号隔离（`account_config`、`GEMINI_APP_RUN_USER_ALIAS`） | 有 | 已实现：`account_alias()` 清理控制字符（实测 `user1\x10\x02` → `user1`）；`connected_mounts()` 按激活账号严格过滤（无记录返回空，不串读其他账号）；支持 `GEMINI_APP_RUN_USER_ALIAS` / `GEMINIDOCK_USER_ALIAS` 覆盖；无配置时回退全部账号 | ✅ |
| 21 | 退出码体系 | 0/2/10/11/12/13/14/15/16/17/18/19/124/130 | 已有 0/2/11/12/13/14/18/124/130；缺 10/15（macOS 专属）、16（续跑耗尽）、17（等人工确认）、19（会话失联） | ⚠️ |
| 22 | 目录/挂载管理 `resolve-mount / setup-roots / connect-folder` | 完整（含自动连接） | `resolve-mount`（`exact`/`parent`/`unconnected` + JSON + 账号字段 + 根目录护栏）、`setup-roots`（校验/列出现有目录）完整；`connect-folder` 仅校验并给出手动授权步骤，**不自动操作系统文件夹选择框** | ⚠️ |
| 23 | `dump / dismiss-backup-prompt / conv-health / conv-activity` | 有 | 均已实现：`dump` 输出状态/最近任务/原生应用 JSON；`dismiss-backup-prompt` 返回 ok JSON；`conv-health` 按任务记录判断健康（不健康 18）；`conv-activity` 输出活动快照（缺记录 1） | ✅ |
| 24 | 原版环境变量兼容 | `GEMINI_APP_RUN_*` 等 | 已支持别名：`GEMINI_APP_RUN_STATE_DIR`、`GEMINI_APP_DEFAULT_MODEL`、`GEMINI_APP_RUN_USER_ALIAS`、`GEMINI_APP_RUN_BIN`；其余 pool/colab 变量因功能不适用未支持 | ✅ |

### C. 安装、生态与扩展

| # | 能力 | 原版 | Windows 版 | 判定 |
|---|---|---|---|---|
| 25 | 安装/卸载/一键接宿主/体检/Skill | `install.sh`、`uninstall.sh`、`setup-agent.sh`、`doctor.sh`、`SKILL.md` | 已提供 Windows 等价：`install.py`（生成 `geminidock.cmd`/`gemini-app-run.cmd`，可选 `--add-path`）、`uninstall.py`（含 `--all` 清理已知宿主配置）、`scripts/setup_agent.py`（Cursor/Codex/Claude Code/Antigravity，自动 `.bak` 与 `--dry-run`）、`scripts/doctor.py`（PASS/WARN/FAIL 体检）、`skills/gemini-app/SKILL.md`、`examples/` | ✅ |
| 26 | 可选扩展：Colab GPU 桥接、`desktop-commander` 本地网关 | 有 | 未移植（属于可选外部扩展，与 Windows 核心链路无关） | ❌ |
| 27 | 额外能力（非原版需求） | 无 | Chrome 网页版回退后端（访客模式可跑）、`--attach`（仅 web）、`models`、`login`、`close` | 加分项（不计入统计） |

---

## 三、实测证据（2026-12-29 / 2026-12-30）

### 零弹窗纯后台（v0.8.0，2026-12-30）

- **机制验证（逐项探针）**：最小化状态下 `SW_SHOWNOACTIVATE` + `SetWindowPos(HWND_BOTTOM)` 显示后：`GetForegroundWindow()` 保持用户原窗口不变；新对话（Invoke）/ `SetValue` / 发送（Invoke）/ 流式回答 UIA 文本实时刷新；切换「任务」、`SelectionItem` 切模型、PostMessage 点击 folder-chip 选文件夹、右上角对话操作菜单 → 重命名对话框均后台完成；管理操作偶发把前台切到 Gemini（如「发起新对话」），用 `AttachThreadInput + SetForegroundWindow` 立刻还原用户原窗口（实测还原成功）。全程未移动真实光标（`SetCursorPos` 仅在旧回退方案里）、未写剪贴板。
- **真实 CLI 端到端（窗口最小化、用户前台为其应用）**：
  - `run`（对话模式，`20261230-111242`）：20s，exit 0；过程无窗口弹出，结束后窗口仍最小化、前台仍为原窗口。
  - `run --model Helium --conv-title "GDWin 后台派发测试"`（对话模式，`20261230-111334`）：38s，exit 0；`result.md` = `1+1 等于 2。` + `DONE`；后台模型切换与后台重命名均成功。
  - `run`（任务模式+文件夹，`D:\Code\DMES\gdwin-bgtest-1138`，`20261230-111428`）：47s，exit 0；后台完成「新建对话 → 切任务模式 → 附加已连接文件夹 DMES → 发送 → 等 result.md」；`result.md` = `BG_TASK_OK` + `DONE`；任务进行中日志持续刷新（贴底显示下 UIA 实时）；结束后窗口恢复最小化、前台不变。
  - `check --backend native` / `models --backend native` 回归正常（最小化状态下读取模型列表 `Helium / Neon / Carbon`）。
  - `tests/test_e2e.py` 离线回归 62 项断言全部通过。
- **说明**：期间验证用的测试对话留在用户侧栏（`OK`、`简短确认`×2、`GDWin 后台派发测试`、`任务执行拒绝`、任务测试对话），可手动删除。

### v0.7.0 及以前

- **mock 回归套件**：`python tests/test_e2e.py` → **62 项断言全部通过**（含账号清理/多账号严格隔离/`resolve-mount`、草稿备份、新子命令、`--steer-file` 消费、CLI 新参数解析等）。
- **native 任务模式 + 真实改代码/跑命令**（17:49，`gdwin-verify-tmp`）：55s 成功；`calc.py` `add()` 由 `a-b` 改为 `a+b`；`verify_out.txt` = `hello gdwin` / `add(2,3)=5`；Gemini 自己运行 `python -c "import calc; print(calc.add(2,3))"` 输出 `5` 写入 `result.md`（末行 `DONE`）。
- **native MCP 真实 stdio 端到端**（17:50–17:52，`gdwin-mcp-tmp`）：`initialize` → `tools/list` → `dispatch(timeout=5, wait_seconds=2)` 2.1s 返回 `running`（`pid=49388`、`task_id=20261229-175037`、`result_path`、`log_path`）；运行中 `ping` 0.00s、`status(task_id)` 0.00s；轮询到 `completed`，`conv_id=app-20261229-175037`，`mcp_out.txt=MCP_NATIVE_OK`，`result.md` 末行 `DONE`。
- **native 对话模式 + 模型切换**（13:14–13:17）：最小化起点 `--model neon` 派发 190s，exit 0，`result.md` = `MODEL_TEST_OK5` + 代码块 + `DONE`，`model_label=Neon`。
- **native 任务模式通路**（11:21、11:22）：派发 36s，Gemini 读 `brief.md`、列目录并写 `result.md`（`GDWIN_TASK_OK` / `DONE`）；任务模式追问 52s（`FOLLOWUP_OK/SECOND/DONE`）。
- **v0.6.0 新增命令实测**：
  - `resolve-mount`：精确/子目录/未连接分别输出 `exact` / `parent` / `unconnected`（JSON 含 `active_user_alias=user1`、`connected_folders`）。
  - `setup-roots`：无参数列出 `D:\Code\DMES`；带已连接目录 `mode=exact` rc=0；不存在的目录跳过。
  - `connect-folder`：已连接 rc=0；未连接（`D:\Code`）打印手动授权步骤 rc=13。
  - `read-model`：`{"model_readable": true, "model_tier": "Helium", "message": ""}` rc=0；`--backend web` 返回 `model_readable:false` rc=1。
  - `conv-health`：已完成任务 rc=0 `{"ok": true, ...}`；运行中/失败记录 rc=18 `{"ok": false, ...}`。
  - `conv-activity`：已完成任务 rc=0 含 `in_progress:false`；不存在 rc=1。
  - `pool-status` rc=0 输出单窗口说明；`pool-free` 已连接空闲 `idle=1 busy=0 total=1` rc=0，未连接 rc=1；`prepare-pool` 已连接 rc=0 提示无需预建；`dismiss-backup-prompt` 返回 `{"ok": true}` rc=0；`dump` 输出 JSON 含 native 应用/账号/已连接目录/最近任务。
  - `install.py --dry-run` 与临时 prefix 实测生成 `geminidock.cmd` / `gemini-app-run.cmd`（内容指向当前 Python + `-X utf8` + `geminidock.py`）；`uninstall.py` 临时目录实测删除成功。
  - `scripts/setup_agent.py`：在临时 `USERPROFILE` 下实测写入 `~/.cursor/mcp.json` 与 `~/.codex/config.toml`，重复运行幂等显示无需修改；`uninstall.py --all` 成功移除这两处配置（保留其他内容格式）。
  - `scripts/doctor.py --backend native`：`PASS=7 WARN=1 FAIL=0`（唯一 WARN 为尚未在本机宿主配置挂载 MCP）。
- **侧栏重命名（v0.7.0）**：底层 `rename_conversation` 将临时对话 `项目开发与任务执行` 改名为 `GDWin 重命名测试`，侧栏列表确认；`--conv-title "GDWin 标题测试"` 派发（107s，`TITLE_OK`）后侧栏出现 `GDWin 标题测试` 且元数据 `conv_title` 一致；`rename-conv --conv-id app-20261229-183050 --title "GDWin 标题二"` 返回 `{"ok": true, "title": "GDWin 标题二"}`，侧栏确认。
- **`--steer-file` 中途插话（v0.7.0）**：首次实测暴露取消生成会弹「要取消生成回答吗？」（不要 / 是，取消）确认框 → 补 `_stop_generation` 确认处理；重测（任务模式，10 步进度任务 + 中途插话覆盖 result.md）：51s、exit 0，日志 `检测到中途插话文件… → 检测到仍在生成，先停止当前回答… → 中途指令已发出`，`result.md` = `STEER_APPLIED / DONE`，steer 信号文件被消费删除。
- **状态观测**：`status` / `status --json` / `check --backend native` 正常输出。

### 网络故障插曲（17:28–17:44，已解除）

当时本机系统代理无法访问 Google（应用日志 `curl code 28 → 86`、OAuth 刷新超时；curl 到 google 超时而百度正常），期间重测任务模式失败两次。恢复后全部通过。该环境问题暴露并修复/加固了：
1. 最小化时 UIA 冻结导致任务模式误判 → `_temporarily_visible()`（`096e461`）；
2. 任务模式切换后 `folder-chip` 尚未渲染 → 最多 10s 轮询（`52e38f2`）；
3. 发送判据改为对话文本变长；但应用网络故障时 2 分钟“正在输入”再退回草稿的假象仍无法即时识破，列为已知限制（`096e461`）。

---

## 四、仍待补齐（如需继续向原版靠拢）

1. **仍属架构限制**：真正的多槽会话复用池（单窗口模型）。零弹窗纯后台已在 v0.8.0 实现，但贴底显示期间若桌面完全无遮挡，应用窗口可能在最底层可见（非弹窗、不抢焦点）。
2. **成本较高/剩余项**：`--quality-gate` 质量门、长任务自愈（20h 主动重启/崩溃重启/草稿失联保护）、`connect-folder` 自动操作 Windows 文件夹选择框、退出码 16/17/19 细分、`MAYBE_SENT` 跨调用防重派。
3. **可选扩展**：Colab GPU 桥接、`desktop-commander` 本地回环网关（原版本身标为可选，与 Windows 核心无关）。
4. **已适配但语义需知晓**：`pool-*` 为单槽就绪语义；`--line/--app-tag` 仅元数据（`--conv-title` 与 `rename-conv` 会真实改侧栏标题）；任务模式追问新开任务对话；零弹窗后台通道不响应时自动回退旧前台方案（`GEMINIDOCK_NATIVE_FOREGROUND=1` 可强制旧行为）。

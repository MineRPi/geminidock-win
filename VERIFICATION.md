# 覆盖验证报告：Windows 版 vs 原版 GeminiDock v1.5.0

- 验证日期：2027-01-01（v0.11.0 同步上游 v1.5.0 加固）
- 被检对象：`geminidock-win` v0.11.0（已提交见 git 记录）
- 对照基准：`hejingzhouai/geminidock` `v1.5.0` / `main`（commit `e329fefe`，对照 v1.4.0..v1.5.0 全部变更）

## 一、总体结论

**核心子代理链路全部覆盖并实测通过；零弹窗纯后台、长任务自愈、任务模式原地追问与自动连接文件夹均已落地；仅剩 1 项可选外部扩展未移植。**

- **核心链路（已全部实测）**：CLI / MCP 三工具、`.gemini-task/<id>/result.md` + 末行 `DONE`、native 任务模式 + 已连接文件夹（Gemini 自己读 `brief.md`、**实际修改 `calc.py`、新建 `verify_out.txt`、执行 `python` 命令并输出 `5`**、自己写 `result.md`）、native 对话模式、模型切换、追问续做、MCP 异步 `running` / `status` / 并发 `ping`。
- **v0.6.0 新补齐**：`resolve-mount`、`setup-roots`、`connect-folder`、`read-model`、`dump`、`conv-health`、`conv-activity`、`dismiss-backup-prompt`、`pool-status` / `pool-free` / `prepare-pool`（单槽兼容语义）、多账号严格隔离、原版环境变量别名、草稿备份、退出码 `12` / `18`、`install.py` / `uninstall.py`、`scripts/setup_agent.py`、`scripts/doctor.py`、`skills/gemini-app/SKILL.md`。
- **v0.7.0 新补齐**：侧栏对话真实重命名（`--conv-title` 与新增 `rename-conv`，经「更多选项 → 重命名」对话框写入并校验）、`--steer-file` 中途插话（自动处理「要取消生成回答吗？」确认弹窗，停止当前生成并在同一对话发送新指令）、`MAYBE_SENT`（按下回车未确认时不再重新键入，错误信息带 `MAYBE_SENT` 且任务元数据 `maybe_sent: true`）。
- **v0.8.0 新补齐（零弹窗纯后台）**：窗口用 `SW_SHOWNOACTIVATE` + `SetWindowPos(HWND_BOTTOM)` **贴到 z 序最底层显示**（不激活、不抢前台、不遮挡其它窗口），Chromium 继续渲染并持续刷新 UIA 树；提示词走 UIA `ValuePattern.SetValue`（异步，轮询回读校验）+ `Invoke`「发送」按钮；切换任务模式用 `TogglePattern`；附加文件夹 / 菜单用 `PostMessage` 后台点击；重命名走右上角「对话操作菜单 → 重命名」对话框；被抢的前台立刻归还用户原窗口，结束恢复最小化。后台通道走不通时自动回退 v0.7.0 的前台方案（`GEMINIDOCK_NATIVE_FOREGROUND=1` 可强制旧行为）。
- **v0.9.0 新补齐**：
  - **长任务自愈**：`native_metrics.jsonl` 记录 probe/dispatch 耗时与超时；慢判定（最近 5 次 probe 中位数 > 15s 或连续 2 次发送超时）；命中即备份草稿并重启 `Gemini.exe`（WM_CLOSE → 兜底强杀 → 重新拉起 → 探活 → 压回最小化并还原前台）；`Gemini.exe` 连续运行 ≥ 20h 且无运行中任务、无草稿时在下次派发前主动预防重启；重启冷却 30 分钟；等待期间 `SetThreadExecutionState` 防休眠；应用被关闭/崩溃 1.5s 内中止（不强行拉起）；任务模式对话提前停顿自动续跑 1 次（再停顿退出 16）、停在「需要注意」超 300s 退出 17、续聊标记失联退出 19。
  - **交回自检 `--quality-gate`**：机检首行状态 / 五段式章节 / 验收文件存在性 / 验证数字证据，不达标同会话（任务模式新任务对话）追问最多 2 轮，仍不达标降级 `状态: partial`；支持 `--quality-gate`、`GEMINI_APP_QUALITY_GATE` 与任务书 `状态: ok|partial|blocked` 三种启用方式，真机实测通过（首答 1 条 → 追问 1 轮 → 五段式 → 通过）。
  - **`MAYBE_SENT` 跨调用防重派**：同目录落拦截标记，后续 `run` 直接 14 拒绝；`dismiss-maybe-sent [--dir]` 清除；原任务已完成自动解除。
  - **退出码细分**：新增 16（对话提前停顿/续跑耗尽）、17（等人工确认超时）、19（续聊会话失联）；11 增加应用被关闭/崩溃中止。
  - **发送鲁棒性**：后台发送「输入框仍是原草稿」判定下安全重试 Invoke ↔ PostMessage 后台点击（最多 3 次，不会重复发送）。
- **v0.10.0 新补齐**：
  - **任务模式追问原地续聊**：先校验上一轮任务指纹（必要时按记录标题切回原对话）、确认仍在任务模式、必要时重新附加已连接文件夹，然后**在同一对话**发送新一轮任务书（措辞改为「沿用本对话上下文」并指向上一轮 `result.md`）；任一条件不满足自动回退为新开任务对话 + 上轮 `result.md`；元数据记录 `followup_inplace`。
  - **`connect-folder` 自动连接**：自动点开任务模式的文件夹菜单 →「添加新文件夹」→ 系统「选择文件夹」对话框（Alt+D 地址栏导航到目标目录 → 点「选择文件夹」）→ 等 `connected_folders.json` 登记；失败关闭残留对话框并回退手动授权步骤（退出码 13）。
- **v0.11.0 新补齐（同步上游 v1.5.0 跨平台修复）**：
  - 任务 ID 升级为 `YYYYMMDD-HHMMSS-<UUID>`，跨项目同秒派发不碰撞；MCP `status(task_id)` 防路径遍历/符号链接逃逸、重复标识拒绝盲猜。
  - MCP JSON-RPC/参数/布尔/有限数值校验、`-` 开头选项注入拦截、后台临时文件与子进程异常清理、`status` 30s 超时。
  - `--quality-gate` 严格解析「验证」章节（不被其它章节数字误满足，支持列表式验证段）。
  - 任务/自愈状态文件原子写（唯一临时文件 + 清理残留）；派发锁按 token 只释放自己持有的锁；`--timeout/--poll` 拒绝 NaN/Inf；模型切换失败退出 14 不误发；`pool-free` 增加 reserved/unusable 计数。
  - 跳过 macOS/扩展专属：`ax_helper.swift`/AX 锁屏唤醒与 IME 诊断、`install.sh/uninstall.sh/setup-*.sh`（swiftc SDK 回退）、Colab MCP Bridge、`desktop-commander`，以及多槽复用池/续聊就绪等待/侧栏认领等单窗口模型不适用的逻辑。
- **仍无法/未覆盖（1 项）**：可选 Colab GPU / desktop-commander 扩展。
- **部分覆盖（2 项）**：会话复用池（Windows 单窗口模型，单槽就绪语义）、四重防串话（有锁/忙碌/草稿/指纹/隔离声明/多账号隔离，但无侧栏会话池校验）。

覆盖统计（按原版能力 26 项，另 1 项为 Windows 版额外能力）：
**✅ 23 项 · ⚠️ 2 项 · ❌ 1 项**（v0.5.2 时为 10 / 6 / 10 → v0.6.0 15 / 7 / 4 → v0.7.0 16 / 7 / 3 → v0.8.0 17 / 7 / 2 → v0.9.0 21 / 4 / 1 → v0.10.0 23 / 2 / 1 → v0.11.0 23 / 2 / 1）。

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
| 5 | 同会话追问 `--conv-id` | 原任务对话里续聊 | **v0.10.0 原地续聊**：任务模式追问先在同一对话继续（校验任务指纹 / 必要时按标题切回；确认任务模式；必要时重新附加文件夹；提示词沿用对话上下文并指向上轮 `result.md`）；校验或附加失败自动回退「新开任务对话 + 上轮 `result.md`」。真机验证：任务完成后同对话仍保持任务模式与文件夹附加，同对话追问 `list_dir` 调用成功、`write` 写 `result.md`+`DONE`；CLI `--conv-id` 追问日志确认走原地续聊（当时 Google 侧策略拒绝 `view_file` 读取，属外部限制） | ✅ |
| 6 | MCP 工具 `dispatch/followup/status` 及参数、返回结构 | `mcp_server.py` | 三工具名、必填项、返回字段对齐；v0.11.0 补齐 JSON-RPC/参数/布尔/有限数值校验、`-` 选项注入拦截、`status(task_id)` 目录边界与重复标识拒绝；native stdio 实测：`dispatch(wait_seconds=2)` 2.1s 返回 `running`，运行中 `ping`/`status` 0.00s，轮询到 `completed`，`mcp_out.txt=MCP_NATIVE_OK` | ✅ |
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
| 16 | 防重复发送 `MAYBE_SENT` | 发送未确认标 `MAYBE_SENT` 不重派 | 送达判据为「对话文本变长」+ 30s 探测；**输入框仍是原草稿时才算未发送并可安全重试**（Invoke ↔ PostMessage 后台点击，最多 3 次）；已按发送但未确认 → `MAYBE_SENT`（退出 14、元数据 `maybe_sent: true`），且在同目录写防重派拦截标记，**跨调用**再次派发直接 14 拒绝，`dismiss-maybe-sent` 清除或原任务已完成自动解除。真机实测验证了草稿停留时重试成功、拦截/清除可用 | ✅ |
| 17 | 长任务自愈（20h 重启、崩溃重启、客户端关闭即中止、保持唤醒） | 有 | **v0.9.0 已实现并实测**：健康指标 `native_metrics.jsonl` + `app_health.json` + `alerts.jsonl`；慢/卡判定（5 次 probe 中位数 >15s 或连续 2 次发送超时）→ 备份草稿后自动重启 `Gemini.exe`（WM_CLOSE → 兜底 taskkill → 重启 → 探活 → 最小化并还原前台）；运行 ≥20h 且无运行中任务/无草稿 → 派发前主动预防重启；重启冷却 1800s；重启后清理应用恢复的残留草稿（先备份）；等待期间 `SetThreadExecutionState` 防休眠；应用被关闭/崩溃 1.5s 内以 11 中止；任务提前停顿自动续跑 1 次（再停 16）、「需要注意」超时 17、会话失联 19。说明：不支持任务进行中的盘中重启（应用关闭/崩溃即中止，不强行重新拉起） | ✅ |
| 18 | `--steer-file` 中途插话、`--quality-gate` 自检追问 | 有 | **`--steer-file` 已实现并实测**（中途插话/确认框）；**`--quality-gate` v0.9.0 已实现并真机实测**：机检首行状态、五段式章节（结果/改动/验证/没做完/要我接手）、验收文件存在性、验证数字证据（v0.11.0 起严格只读「验证」章节并支持列表式）；不达标追问最多 2 轮（任务模式新任务对话改 `result.md`，对话模式同会话重发完整回答），仍不达标降级 `状态: partial` 并追加未过项说明；支持 `--quality-gate` / `GEMINI_APP_QUALITY_GATE` / 任务书 `状态: ok|partial|blocked` 启用，元数据记录 `quality_*` 字段；web 后端提示忽略 | ✅ |
| 19 | `--conv-title` / `--line` / `--app-tag` / `rename-conv` | 侧栏标题与元数据 | `--conv-title` 任务完成后**真实重命名**对话（v0.8.0 起走右上角「对话操作菜单 → 重命名」对话框、全程后台；实测 `GDWin 后台派发测试`）；`rename-conv` 用记录的原标题或最近任务定位并改名；`--line` / `--app-tag` 仅写入元数据 | ✅ |
| 20 | 多账号隔离（`account_config`、`GEMINI_APP_RUN_USER_ALIAS`） | 有 | 已实现：`account_alias()` 清理控制字符（实测 `user1\x10\x02` → `user1`）；`connected_mounts()` 按激活账号严格过滤（无记录返回空，不串读其他账号）；支持 `GEMINI_APP_RUN_USER_ALIAS` / `GEMINIDOCK_USER_ALIAS` 覆盖；无配置时回退全部账号 | ✅ |
| 21 | 退出码体系 | 0/2/10/11/12/13/14/15/16/17/18/19/124/130 | 已有 0/2/11/12/13/14/16/17/18/19/124/130；10/15 为 macOS 辅助功能权限/编译专属，不适用于 Windows。16（停顿/续跑耗尽）、17（等人工确认超时）、19（会话失联）v0.9.0 已补齐（单测覆盖，真实触发依赖特定卡顿/确认卡片场景） | ✅（Windows 适配） |
| 22 | 目录/挂载管理 `resolve-mount / setup-roots / connect-folder` | 完整（含自动连接） | `resolve-mount`、`setup-roots` 完整；**`connect-folder` v0.10.0 自动连接并实测**：任务模式 → 文件夹菜单 →「添加新文件夹」→ 系统「选择文件夹」对话框（Alt+D 地址栏导航；该对话框的「文件夹:」输入框不接受完整路径）→ 确认 → 等 `connected_folders.json` 登记；失败自动关闭对话框并回退手动步骤（退出码 13）。真机两个新目录实测成功（菜单可立即看到并可附加） | ✅ |
| 23 | `dump / dismiss-backup-prompt / conv-health / conv-activity` | 有 | 均已实现：`dump` 输出状态/最近任务/原生应用 JSON；`dismiss-backup-prompt` 返回 ok JSON；`conv-health` 按任务记录判断健康（不健康 18）；`conv-activity` 输出活动快照（缺记录 1） | ✅ |
| 24 | 原版环境变量兼容 | `GEMINI_APP_RUN_*` 等 | 已支持别名：`GEMINI_APP_RUN_STATE_DIR`、`GEMINI_APP_DEFAULT_MODEL`、`GEMINI_APP_RUN_USER_ALIAS`、`GEMINI_APP_RUN_BIN`；其余 pool/colab 变量因功能不适用未支持 | ✅ |

### C. 安装、生态与扩展

| # | 能力 | 原版 | Windows 版 | 判定 |
|---|---|---|---|---|
| 25 | 安装/卸载/一键接宿主/体检/Skill | `install.sh`、`uninstall.sh`、`setup-agent.sh`、`doctor.sh`、`SKILL.md` | 已提供 Windows 等价：`install.py`（生成 `geminidock.cmd`/`gemini-app-run.cmd`，可选 `--add-path`）、`uninstall.py`（含 `--all` 清理已知宿主配置）、`scripts/setup_agent.py`（Cursor/Codex/Claude Code/Antigravity，自动 `.bak` 与 `--dry-run`）、`scripts/doctor.py`（PASS/WARN/FAIL 体检）、`skills/gemini-app/SKILL.md`、`examples/` | ✅ |
| 26 | 可选扩展：Colab GPU 桥接、`desktop-commander` 本地网关 | 有 | 未移植（属于可选外部扩展，与 Windows 核心链路无关） | ❌ |
| 27 | 额外能力（非原版需求） | 无 | Chrome 网页版回退后端（访客模式可跑）、`--attach`（仅 web）、`models`、`login`、`close` | 加分项（不计入统计） |

---

## 三、实测证据（2026-12-29 / 2026-12-30 / 2026-12-31 / 2027-01-01）

### v0.11.0 同步上游 v1.5.0（2027-01-01）

- **上游范围**：`hejingzhouai/geminidock` v1.4.0（`342a39b2`）→ v1.5.0（`e329fefe`），23 个提交、18 个文件变更，发布说明含 9 个社区修复 PR（#23–#27、#29–#31、#36）。
- **已移植到 Windows**：
  - `geminidock.py`：任务 ID 改为 `YYYYMMDD-HHMMSS-<UUID>`；`_atomic_write_text`（唯一临时文件 + `os.replace` + 失败清理）用于 `save_json`；`dispatch_lock` 写入并校验唯一 token，只释放自己持有的锁；`--timeout` / `--poll` 拒绝 NaN/Inf；native 模型切换失败映射为退出码 14 不再误发；任务元数据新增 `model_tier` / `model_readable`；`pool-free` 增加 `reserved_count` / `unusable_count`（单窗口恒 0）；任务/目录 mtime 读取容错。
  - `mcp_server.py`：完整对齐上游 #26/#36 边界加固——非对象 JSON 请求 -32600、方法/id/params/arguments 严格校验、布尔与有限数值参数校验、必填/可选字符串参数与空字节/`-` 前缀拦截、`timeout_min<=0` 拒绝、`status(task_id)` 目录边界校验（防路径遍历与符号链接逃逸）、重复 `task_id`/PID 拒绝盲猜、`_run_dispatch` 启动失败清理临时文件并返回错误、后台脱离进程同时清理 brief/out 临时文件、`status` 子进程 30s 超时与 OSError 处理、`status` 复读进程退出竞态。
  - `gd_quality.py`：验证段改为严格限定在「验证」章节内提取，支持标题/粗体/列表式写法，遇到下一章节标题停止；其它章节数字不再误满足验证证据要求。
  - `gd_heal.py`：指标滚动裁剪与 `app_health.json` 改用原子写（唯一临时文件 + 清理残留）。
- **跳过项（macOS / 外部扩展 / 架构不适用）**：`ax_helper.swift`（AX 精确模型名/锁屏唤醒/IOPMAssertion 保活/JSON NaN 清洗）、`install.sh`/`uninstall.sh`/`setup-*.sh`（swiftc SDK 回退、macOS 危险目录保护、desktop-commander/TOML 配置处理）、`colab_mcp_bridge.py`、`run_status.py`（Windows 无此独立宿主脚本）；多槽会话复用池 `pool_availability`/`pool-status`/`pool-free` 精确槽位统计、续聊就绪等待（`GEMINI_APP_FOLLOWUP_READY_WAIT_SEC`）、新对话侧栏认领与 pinned 聊天扫描（Windows 单窗口 + 任务元数据模型无此机制）。
- **离线回归**：`python tests/test_e2e.py` → **104 项断言全部通过**（原 91 项 + 新增 13 项：任务 ID 格式/同秒唯一、NaN/Inf 参数拒绝、MCP 数值/选项注入/路径遍历/重复标识/非对象请求 5 项、验证段精确解析 2 项、原子写无残留 2 项）。
- **真机**：本次为跨平台逻辑与参数校验加固，未改动 UIA / 窗口 / 发送主链路，未新增真机测试；Gemini 应用状态未触碰。

### v0.10.1 冷启动优化（2026-12-31 晚）

- **根因实测**：在本 agent 环境（`HTTP_PROXY/HTTPS_PROXY=http://127.0.0.1:62862`）里直接启动 `Gemini.exe`，应用继承代理变量 → 日志 `Failed to request access token: 2` / `curl_api.cc Remapped curl code 6`，冷启动窗口长时间全黑（UIA 读不到输入框）；剥离代理变量后 5.4s 就绪。`connect(launch=True)` 与自愈重启现在都传 `launch_env()`（去掉代理变量，保留其余环境）。
- **启动画面（splash）**：冷启动 +3.0s 先出现同 class/标题 `Gemini` 的 540×184 小窗，旧 `find_main_window` 会命中它；改为按 `rcNormalPosition` 尺寸过滤（≥420×260）并选面积最大者，实测冷启动 0.8s 即定位真正主窗口。
- **性能**：`find_main_window` 320ms → 0.79ms/次（枚举窗口 + `QueryFullProcessImageNameW`，不再 spawn tasklist）；`_app_pids` 289ms → 13ms（Toolhelp 快照）。
- **冷启动时序**：立即最小化（0.8s 检测到窗口即压回，不动前台）→ 最小化静默加载至 6s 宽限期 → 贴底显示促 UIA 刷新 → 就绪后观察 1.2s 防 Electron 再次自显，必要时再压回并还前台。真机：`check --backend native` 冷启动 rc=0、总耗时 11.1s（connect 9.4s 就绪），结束后窗口仍最小化、前台不是 Gemini；`connect(launch=True)` 复测 9.1s 就绪。
- **自愈重启**：`restart_gemini_app` 复用上述逻辑（干净环境 + 快速查找 + splash 过滤 + 6s 宽限期），真机重启总耗时 9.7s、探活 2.2s，重启后窗口保持最小化、前台不变。
- **注意**：期间遇 Google 网络/代理波动，个别冷启动加载超过 60s 会按超时失败（退出 11），属网络环境问题；已把冷启动就绪等待上限从 30s 提高到 60s。
- **离线回归**：`tests/test_e2e.py` 91 项断言全部通过（新增 `launch_env` 剥离代理、冷启动常量 2 项）。

### v0.10.0 任务模式原地追问 / connect-folder 自动连接（2026-12-30 傍晚）

- **离线回归**：`python tests/test_e2e.py` → **89 项断言全部通过**（新增原地续聊提示词措辞 / 回退措辞 / native 入口存在性 3 项）。
- **任务模式追问原地续聊**（真机）：
  - 先在任务模式对话里用只写文件的指令完成任务（10s 写出 `P5D_OK` + `DONE`）；完成后界面仍显示 `移除附加的文件夹`、文件夹 chip `DMES` 且 `folder_attached=True`，不再必然断连。
  - 同一对话直接追问「调用工具列出根目录前 3 个文件」→ 工具调用成功，回答 `AGENTS.md, antfu-eslint-config-9.5.1.tgz, demeter.zip`（证明同对话连接器存活）。
  - CLI `run --conv-id app-p5d-probe`（`gdwin_p5f`）：日志 `任务模式追问：尝试在上一轮任务对话（p5d-probe）里原地续聊…` → `上一轮任务对话仍保持任务模式与文件夹附加，可原地追问` → 提示词送达；`prompt.md` 为「沿用本对话上下文」版本；回答明确引用上一轮任务并尝试写 `result.md`。
  - 回退路径：对当前对话调用 `resume_task_conversation`（不存在的指纹，timeout=3）→ 3.5s 抛 `ConvLost`，`_run_native` 捕获后进入新开任务对话分支。
  - **外部限制（非代码问题）**：17:00 前后起 Google 侧策略 `3p_tool_sybill_policy` 对本账号任务模式返回 `POLICY_DECISION_DENY`：`client:list_dir` 可用、`write` 可用，但 `client:view_file` / `run_command` / `grep_search` 被拒（DMES 与新目录一致），导致完整「读 brief → 写 result」任务无法跑完；上述同对话工具验证改用 `list_dir` / `write` 完成。
- **`connect-folder` 自动连接**（真机）：
  - 对话框探索：系统「选择文件夹」对话框为 `#32770`（属于 Gemini 进程）；其「文件夹:」编辑框（AutomationId 1152）不接受完整路径（提示 `文件夹名无效`），改用 `Alt+D` 地址栏输入路径回车导航，再点「选择文件夹」（AutomationId 1）→ 对话框关闭，`connected_folders.json` 立即出现新目录，菜单列表即时可见并可附加。
  - CLI 实测：`connect-folder --dir D:/Code/gdwin_cf_probe2`（实际路径用反斜杠）→ 日志 `对话框已导航到 …，点击「选择文件夹」…`、`已连接文件夹：…`，退出码 0，`resolve-mount` 返回 `mode=exact`；测试结束已从 `connected_folders.json` 移除并删除测试目录。
- **清理与还原**：临时开启的系统代理已恢复 `ProxyEnable=0`；测试用已连接目录（`gdwin_cf_probe` / `gdwin_cf_probe2`）及 `gdwin_p5*` 目录已删除；Gemini 应用已重新拉起并压回最小化（测试对话留在侧栏，可手动删除）。

### v0.9.0 长任务自愈 / 质量门 / 防重派（2026-12-30 下午）

- **离线回归**：`python tests/test_e2e.py` → **86 项断言全部通过**（v0.8.0 为 62 项；新增质量门机检/降级/启用规则、自愈指标与慢判定、`MAYBE_SENT` 拦截与 dismiss、退出码 16/17/19、`--quality-gate` 参数解析等 24 项）。
- **基础后台派发回归**（16:26，`_t1`）：34s 成功，`result.md = 1+1 等于 2。`；期间首次 Invoke 未生效，日志 `发送尚未生效（输入框仍是草稿），后台重试第 1/2 次` 后送达（验证发送安全重试）；窗口结束后仍最小化、前台不变。
- **`--quality-gate` 真机实测**（16:27，`_qgtest_dir4`，对话模式）：首答为普通一句 → 日志 `交回自检未过（首行缺少规范状态…；缺少五段式章节：结果、改动、验证、没做完、要我接手），追问第 1/2 轮…` → 第二轮 Gemini 返回 `状态: ok` + 五段式 → `交回自检通过（追问 1 轮后满足规范）` → 24s 完成，`result.md` 223 字（含 `DONE`）。
- **自愈重启真机实测**（16:29–16:30）：以 `GEMINI_APP_MAX_UPTIME_SECS=1` 触发主动预防重启，日志 `[自愈] 触发 Gemini 应用自动重启（入口=dispatch）：主动预防…` → `[自愈] 重启后探活 3.5s（总重启耗时 27.5s）`；`app_health.json` 记录 `restart_count=1`，`alerts.jsonl` 落事件；首测暴露「重启后应用恢复了残留草稿导致草稿保护拦截(12)」→ 增加重启后备份+清空恢复草稿并复测通过（`重启后探活 3.8s`）。
- **连接骨架唤醒**：最小化状态下刚重启的应用 UIA 树只有空壳（`Gemini / 主菜单`），`connect()` 增加临时贴底显示促渲染后找到输入框再还原最小化（实测 2.0s 就绪、窗口仍最小化、前台不变）。
- **环境插曲（非代码问题）**：16:10–16:35 本机系统代理被关闭（`ProxyEnable=0`，`v2rayN` 代理端口 10808 仍可用），Gemini 应用直连 Google 失败 → 表现为回答长时间停在「停止回答」/页面空壳；排查中临时开启系统代理跑完全部真机回归后已还原为关闭。
- **未真机复现项**：退出码 16/17/19 的触发条件（需构造停顿/确认卡片/会话被删），逻辑与单测已覆盖；自愈重启后的后续一回合（16:30 复测）遇网络波动超时 124，重启与派发衔接的其余环节（`_t1`/`_t1b`/`_qgtest` 及 16:29 重启本身）均已实测。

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

1. **仍属架构限制**：真正的多槽会话复用池（单窗口模型）；四重防串话里的「侧栏会话池校验」（依赖会话池）。零弹窗纯后台已在 v0.8.0 实现，但贴底显示期间若桌面完全无遮挡，应用窗口可能在最底层可见（非弹窗、不抢焦点）。
2. **剩余可选项**：任务进行中的盘中自愈（应用关闭/崩溃当前为立即中止退出 11，仅派发前做重启恢复）。
3. **可选扩展**：Colab GPU 桥接、`desktop-commander` 本地回环网关（原版本身标为可选，与 Windows 核心无关）。
4. **已适配但语义需知晓**：`pool-*` 为单槽就绪语义；`--line/--app-tag` 仅元数据（`--conv-title` 与 `rename-conv` 会真实改侧栏标题）；任务模式追问默认尝试原地续聊、失败回退新开对话（`followup_inplace` 记录结果）；`connect-folder` 自动连接会短暂弹出系统「选择文件夹」对话框并抢一下前台，完成后还原；零弹窗后台通道不响应时自动回退旧前台方案（`GEMINIDOCK_NATIVE_FOREGROUND=1` 可强制旧行为）；自动重启会短暂重启 `Gemini.exe` 并压回最小化。

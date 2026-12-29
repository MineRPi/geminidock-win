## 子代理：GeminiDock-Win（Gemini 网页版）

- 工具：`dispatch`（新任务）、`followup`（沿用 `conv_id` 追问）、`status`（查任务/取结果）
- 成果落在 `<项目>/.gemini-task/<task_id>/result.md`，末行 `DONE` 表示完成。
- 默认同步最多等 145 秒；返回 `status: running` 时不要重派，用 `status(task_id=...)` 轮询。
- 任务书必须自包含：Gemini 网页版读不到本地文件，把需要的代码/日志贴进 `brief_text`。
- 拿到 `result.md` 后由你负责把成果落地（改代码、跑测试、写文件），Gemini 只产出文本方案。
- 默认 native 后端驱动 Gemini 桌面应用（`conv_id` 形如 `app-<task_id>`）；没装桌面应用或 `--backend web` 时走网页版（`local-<task_id>` 或真实会话 ID）。同一对话被新 `dispatch` 顶掉后，追问要趁早。

## 子代理：GeminiDock-Win（Gemini 网页版）

- 工具：`dispatch`（新任务）、`followup`（沿用 `conv_id` 追问）、`status`（查任务/取结果）
- 成果落在 `<项目>/.gemini-task/<task_id>/result.md`，末行 `DONE` 表示完成。
- 默认同步最多等 145 秒；返回 `status: running` 时不要重派，用 `status(task_id=...)` 轮询。
- 任务书必须自包含：Gemini 网页版读不到本地文件，把需要的代码/日志贴进 `brief_text`。
- 拿到 `result.md` 后由你负责把成果落地（改代码、跑测试、写文件），Gemini 只产出文本方案。
- 新版前端返回的 `conv_id` 形如 `local-<task_id>`：下一次 `dispatch` 会顶掉该会话，追问要趁早。

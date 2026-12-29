## 子代理：GeminiDock-Win（Gemini 桌面应用 / 网页版）

- 工具：`dispatch`（新任务）、`followup`（沿用 `conv_id` 追问）、`status`（查任务/取结果）
- 成果落在 `<项目>/.gemini-task/<task_id>/result.md`，末行 `DONE` 表示完成。
- 默认同步最多等 145 秒；返回 `status: running` 时不要重派，用 `status(task_id=...)` 轮询。
- 任务书必须自包含：Gemini 网页版读不到本地文件，把需要的代码/日志贴进 `brief_text`。
- 拿到 `result.md` 后由你负责把成果落地（改代码、跑测试、写文件），Gemini 只产出文本方案。
- 默认 native 后端驱动 Gemini 桌面应用：`--dir` 位于应用已连接的文件夹内时走**任务模式**（Gemini 自己读项目里的 `.gemini-task/<task_id>/brief.md` 并自己写 `result.md`，末行 `DONE`）；否则走**对话模式**（任务书内联、回答为文本）。没装桌面应用或 `--backend web` 时走网页版。
- native 可用 `model` 参数切模型：`自动` / `Helium`（日常帮助）/ `Neon`（更深入的分析）/ `Carbon`（代码和复杂工作），别名 auto/helium/neon/carbon。
- `conv_id` 形如 `app-<task_id>`（native）/ `local-<task_id>`（web 新前端）/ 真实会话 ID（web 旧前端）。任务模式的 `followup` 会新开任务对话并把上一轮 `result.md` 作为上下文；对话模式追问要赶在下一次 `dispatch` 之前。

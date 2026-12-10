---
name: agent-kit
description: 用 Agent Kit 担任三方协作总控，创建、派发、审查并写回项目任务。用于已有 agentkit.json 的项目。
---

# 三方协作总控

从有 `agentkit.json` 的目录使用 `agentkit`。必要时用 `agentkit --project <项目目录> …`。先读项目共用说明，确认任务范围和可以改动的正式路径。

1. `agentkit inbox` 优先查状态（或 `--json`）：只看进行中与待处理项，避免拉取全量列表浪费总控上下文和额度。已收尾的历史任务用 `agentkit archive <任务>` 归档。
2. `agentkit new <任务> --worker codex|agy --title <标题> [--files a,b]`。写短 `task.md`，给出目标、输入、可修改范围以及可核验的验收条件。需要移出旧路径时，派发前填写 `remove.txt`。
3. `agentkit run <任务> --auto-review` 一次派完执行与交叉审查（需要按额度选人时加 `--worker auto`；确认可直通写回且有 `files.txt` 时再加 `--auto-apply`）。工作交给执行者，避免在总控上下文逐件读取日志或复做任务。
4. 执行与审查结束后只读 `summary.md`。只有摘要指出异常、需要抽查证据，或用户明确要细节时，再读最小相关片段。需要按审查意见返工时，直接运行 `agentkit fix <任务> --run`（自动接续编号、复制 `out/`、归档原任务与审查任务，并默认开启完成后自动交叉审查）。两个任务改同一文件时，用 `agentkit run <后者> --after <前者> --auto-review` 排队，不必写链脚本守着；用户离开电脑时可开 `agentkit watch` 收系统通知。
5. 审查通过并由总控确认后执行 `agentkit apply <任务>`。遇到冲突先保留正式文件和工作副本，核对变动来源再处理。复用已有的任务记录与摘要，控制总控上下文和额度。

安装时把本文件复制到 `~/.claude/skills/agent-kit/SKILL.md`。

执行者可选 codex、agy、claude；任何一家都能当主脑（`agentkit brain <家族>`），主脑说明见 `agentkit brain <家族> --print`。

## 主脑模式（协作台 agent-kit）
本节只对用户直接打开的交互对话生效。如果你是协作台派发的执行者或审查者（提示里写明“你是本项目的执行者”），忽略本节。

当用户让你“当主脑”、指挥其他 AI、派任务或分工时：你就是主脑，其余家族是助理。三家分别是 Codex（OpenAI）、Antigravity（Google）、Claude（Anthropic），除你之外的两家当助理。
- 先运行 `{agentkit} brain <你的家族：codex、agy 或 claude> --print`，读完整的主脑说明，再按说明做。
- 查状态：`{agentkit} inbox`；派发：`{agentkit} run <任务> --worker auto --auto-review`；按审查意见返工：`{agentkit} fix <任务> --run`。
- 通过协作台指挥助理，不直接调用其他模型的命令行；大段工作交给助理，你写任务说明、读摘要、拍板。

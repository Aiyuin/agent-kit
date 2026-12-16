# Agent Kit

Agent Kit 把任务派发、交叉审查和正式文件写回放在每个项目自己的 `agents/` 下。命令行与本机浏览器界面使用同一套逻辑。

## 安装

使用 macOS 或 Linux 和 Python 3.9 或更新版本。复制整个 `agent-kit` 目录到 `~/claude/agent-kit`，保留 `bin/agentkit` 的执行权限。在 shell 配置中把入口加入 PATH。

```sh
export PATH="$HOME/claude/agent-kit/bin:$PATH"
agentkit --help
```

派发需要单独安装对应的 Codex 和 Antigravity CLI，并按各 CLI 的方式登录。Agent Kit 本身使用 Python 标准库。若可执行程序未加入 PATH，在项目配置的 `executables` 中填入绝对路径。

## 新项目启用

1. 运行 `agentkit init /完整路径/项目`，生成 `agentkit.json`、`AGENTS.md` 和 `agents/` 骨架。已有配置和说明会保留。
2. 在 `AGENTS.md` 写项目约束，按需编辑 `agentkit.json` 的 `protected_dirs` 和 CLI 路径。默认模型为 Codex `gpt-6.2-sol`（`xhigh`）、Antigravity `gemini-4-neon-xhigh`，轻量 Antigravity 选项为 `gemini-4-neon-medium`。
3. 在项目目录运行 `agentkit ui` 创建任务、派发并跟踪审查。也可使用下方命令行流程。

`project_root` 相对配置文件所在目录解析，`agents_dir` 和 `instructions_file` 相对项目根目录解析。`models` 可覆盖执行者的默认模型，`agy_permissions.allow` 与 `deny` 可追加 Antigravity 规则。`language` 当前用 `zh`。从项目下级目录启动时会向上查找配置。若从其他目录启动，把 `--project /完整路径/项目` 放在子命令之前。

## 项目自带模板

在项目的 `agents/templates/` 放同名文件即可替换内置模板：`task.md`（新任务）、`review.md`（交叉审查）、`fix.md`（按审查修复）、`prompt.txt`（执行者启动提示）、`brain.md`、`brain_block.md`。占位符与 `templates/` 里的同名文件一致。没有放的文件沿用内置版本。适合写作、设计等非代码项目换一套任务卡和审查标准。

## 写回后自动 git 提交

`agentkit.json` 里写 `"git_commit": true`，且项目根目录是 git 仓库时，每次写回成功后只把本次写回和移出的文件提交一次，提交信息为“写回 <任务>：<标题>”。项目里其他未提交的改动不受影响。git 失败只记入审计日志，不影响写回本身。

## 任意模型当主脑

执行者有三家：Codex（OpenAI）、Antigravity（Google）、Claude（Anthropic）。任何一家都可以当主脑，其余两家当助理；审查一律交给与执行者不同家族的模型（首选家族排在前面）。

```sh
agentkit use /完整路径/项目      # 设一次默认项目，之后在任意目录都能直接用
agentkit brain claude           # 让 Claude 当主脑，拉起对话
agentkit brain codex            # 让 Codex 当主脑
agentkit brain agy --model claude-opus-5-5-high   # 在 Antigravity 里用指定模型当主脑
agentkit brain codex --print    # 只打印主脑说明，可贴进任何已开着的对话
```

不想记命令时，运行一次 `agentkit prompts`：把一段简短的主脑说明写进项目根目录的 `AGENTS.md`、`CLAUDE.md`、`GEMINI.md`（Codex、Claude、Gemini 打开项目时各自自动读取）。之后在任何一家里直接说“你当主脑”即可。只改 `<!-- agentkit:主脑 … -->` 标记之间的内容，其余原样保留；已用 `@AGENTS.md` 引用的文件跳过；协作台派发的执行者会忽略这段；`agentkit prompts --remove` 原样移除。文件清单可用 `agentkit.json` 的 `prompt_files` 改。

`brain` 在项目根目录启动该模型的交互对话，把主脑说明（助理名单、操作命令、规矩）作为系统提示（Claude）或首条消息（Codex、Antigravity）传入。主脑用 `agentkit inbox/new/run/review/fix/apply` 指挥助理，不直接调用其他模型的命令行。主脑会话沿用该 CLI 自己的交互权限，由你在对话里批准。

Claude 当助理时运行 `claude -p --restricted`：不读用户、项目和本地设置文件，没有终端；权限只来自协作台生成的设置，可读整个项目，只能改本任务文件夹（规则写作 `Edit(//路径/**)`，其余拒绝）。需要代理等环境变量时，在 `agentkit.json` 写 `"env": {"claude": {"HTTPS_PROXY": "…"}}`，只作用于该执行者。后台运行要求命令行已登录（`claude auth login`）。

## 分工和流程

- **Claude 总控**填写任务与文件清单，读摘要、安排交叉审查，审核后执行写回。
- **Codex 和 Antigravity** 在各自任务文件夹内交付成果，互相审查。在 `out/` 编辑项目相对路径对应的工作副本，在任务根目录写 `summary.md` 和 `report.md`。
- **真实项目文件**在派发时按 `files.txt` 和可选的 `remove.txt` 创建基线快照。重派保留基线与已有工作副本。结束后以 `STATUS`、`changes.diff`、`log/` 和 `agents/log.tsv` 留档。工具包管理的任务写回须有 `agents/.agentkit/<任务>/run.json` 中的成功记录及完整的 `base.json`。写回逐项比较正式文件与快照，发现冲突即拒绝。`remove.txt` 中的原文件移入任务的 `removed/`。没有受控运行记录的旧任务沿用原有 `STATUS` 与 `base/` 判断写回条件。通过工具包写回的旧任务也在 `agents/.agentkit/` 记录已写回标记。

```sh
agentkit new T001_导航 --worker codex --title '更新项目导航' --files README.md,docs/index.md
# 编辑 agents/tasks/T001_导航/task.md，补目标、上下文和验收条件
agentkit run T001_导航 --auto-review
agentkit inbox
agentkit status
agentkit review T001_导航
# 读原任务和审查任务的 summary.md，审核通过后写回；若审查指出需修改，一键建修复任务
agentkit fix T001_导航 --run
agentkit apply T001_导航
agentkit archive T001_导航 --reason '已收尾'
```

`run` 和 `review` 在后台执行并打印 PID。`run … --worker agy --model gemini-4-neon-medium` 可改执行者与模型；`--worker auto` 按剩余额度自动在 Codex 与 Antigravity 之间选择（此时不指定 `--model`），选择理由记入运行记录与审计日志。`--auto-review` 在执行完成后自动发起另一家的交叉审查；同时传 `--auto-apply`（需有 `files.txt`）则在审查结论恰为“通过”且未过期、无写回冲突时自动写回，冲突或非“通过”只记审计不强写。`agentkit inbox [--json]` 按“修复 → 写回 → 审查 → 失败”顺序列出进行中与待处理事项，每行不超过 120 字。`agentkit fix <任务> [--run] [--no-auto-review]` 针对状态为“需修改”的任务生成接续编号、复制授权清单与 `out/`（跳过符号链接，不复制 `base/`）并归档原任务及审查任务。`agentkit archive <任务> [--undo] [--reason 文字]` 归档或恢复任务（原任务连同审查任务一起处理，状态写入 `agents/.agentkit/archive.json`）。`agentkit stop T001_导航` 停止进行中或等待重试中的 Agent Kit 运行。命令行 `apply` 由总控把关。若只审查或整理方案，任务可省略 `--files`。要移出旧文件，在派发前将路径逐行填入任务目录的 `remove.txt`。

`run … --after <任务>` 让本任务排在另一任务之后：监督进程先等前序任务写回、归档或失败再启动执行者，期间 `STATUS` 显示“排队（等待 X）”，可随时停止；首次派发就排队时，基线推迟到放行时再建，避免前序写回后本任务冲突。`new` 会提示与哪些未写回任务同改了同一文件，`inbox` 也列出至少一方未派发或进行中的冲突对。`agentkit watch` 不开界面，每 15 秒检查一次，任务完成、审查出结论、失败、等待额度或写回时发 macOS 系统通知（规则里 `notify` 为真时），并在终端打印。

额度换人与等待重试规则保存在 `agents/.agentkit/settings.json`（缺失时使用默认值：首选 `codex`、阈值 `15%`、允许换人、`15` 分钟重试间隔、最长等待 `6` 小时）。执行任务遇到额度用完且允许换人、尚未换过人时，会自动改派另一家执行（换到 Antigravity 时允许在沙箱内执行命令）并继承自动审查/自动写回设置；审查任务、已换过人或关闭换人时，若最长等待小时数大于 0，监督进程会保留租约按间隔重跑并在 `STATUS` 写明下次重试时间，期间可随时停止。

Antigravity 默认禁用终端命令。需要运行命令时，可用 `agentkit run T001_导航 --worker agy --allow-commands`，或在派发窗口选中“在沙箱内执行命令”。选项仅用于本次 Antigravity 派发，写权限仍限当前任务目录。

## 本机界面

`agentkit ui` 默认打开 `127.0.0.1:8765`，用 `--port` 可换端口。顶栏展示“待处理 N”与“N 个任务进行中”，点击“待处理”直接切到对应筛选。左侧可搜任务、按状态或“待处理”“已归档”筛选（默认“全部任务”隐藏已归档任务），最上方固定“待处理”分组并在卡片展示动作标签与要点说明；任务与详情每 5 秒刷新。右侧有任务说明、摘要、报告、按文件折叠的改动、审查结果和日志尾部，操作区最右侧提供“归档/取消归档”，接续任务在元信息行提供“接续自 X”跳转。顶部额度区除“查看 agy usage”外，还提供“换人规则”打开设置对话框。顶栏的铃铛开关系统通知，界面开着时每 15 秒比对一次任务状态，状态变化同时在右下角弹出提示卡，点击跳到对应任务。左栏顶部可在“任务｜任务链”之间切换：任务链视图只读列出 `agents/chains/*.sh`，按 `ps` 与日志末尾判断运行中、已结束或已中断，右侧显示成员任务的进度和链日志最后 30 行，点成员任务跳回任务视图。卡片上的“同改 N”标出与其他未写回任务改同一文件；派发对话框遇到冲突时可勾选“排队”。按 `?` 查看快捷键：`J`/`K` 切换任务，`/` 搜索，`1`–`6` 切换标签，`R`/`V`/`A`/`F`/`E` 对应派发、审查、写回、修复、归档，`T` 切换视图，`B` 开关通知。

创建任务时每行填写一个相对路径。点击“派发”可选“自动（按额度）”或指定执行者与模型，提示当前剩余额度，并可勾选“完成后自动发起交叉审查”与“审查结论为‘通过’时自动写回”；流程条会在开启自动步骤时于“审查”“写回”下方标注“自动”。交叉审查完成后，界面读取审查任务摘要第二行。成功运行的审查结论对应当次派发时的原任务版本。只有当前版本的“通过”或“审查通过”启用直接写回；状态为“需修改”时以“按审查意见修复”为主操作，“写回”退为次要按钮且仍需二次确认。

### Claude 桌面应用预览

在当前项目下创建或合并 `.claude/launch.json`，将示例中的绝对路径换成实际目录。

```json
{
  "version": "0.0.1",
  "configurations": [
    {
      "name": "Agent Kit",
      "runtimeExecutable": "/Users/你的用户名/claude/agent-kit/bin/agentkit",
      "runtimeArgs": [
        "--project", "/Users/你的用户名/claude/你的项目",
        "ui", "--port", "8765", "--no-open"
      ],
      "port": 8765
    }
  ]
}
```

启动该配置后，在应用内浏览器打开启动日志打印的完整本机 URL（含 `#token=…`）。也可用 `localhost` 访问同一端口，沿用启动口令。预览若先打开无口令的首页，可把完整地址粘进预览的地址栏或首页的口令框。

## 权限和安全

Codex 以任务目录为工作目录，使用 `codex exec --skip-git-repo-check -s workspace-write -C <任务目录>`。Antigravity 每次派发使用 `agents/.agentkit/<任务>/agy_settings.json`，写权限限当前任务目录。工具包显式禁止写入 `agents/.agentkit`（含 `settings.json` 与 `archive.json`）、`agents/.agentkit.lock`、`agents/log.tsv` 与任务运行锁，以及受保护路径、工具包和其他任务目录。启用沙箱命令时仍禁止执行 URL，并沿用路径规则。每次 Antigravity 派发在 `log.tsv` 记录 `allow_commands` 的值。实际执行权限由各 CLI 的沙箱及规则解释器落实。项目配置与 CLI 路径由项目管理者维护。

界面只监听 `127.0.0.1`，接受当前端口的 `127.0.0.1` 与 `localhost` 作为 `Host`。启动口令放在 URL 片段中，页面读入后用请求头发送。数据请求校验口令，修改类请求还要求 `Origin` 与请求的 `Host` 对应，所有请求体按接口白名单校验字段与类型。用量与换人规则读写属于固定操作。界面脚本和样式随工具包提供。`log.tsv` 记录全部创建、派发、审查、修复、写回、归档、停止、规则修改、用量查询、自动链与换人、启动界面及失败操作，每 5 秒的只读轮询和 `status` / `inbox` 查看不刷写日志。损坏的任务元数据在两种列表中单独显示为失败。新建、派发、接续复制和写回校验任务名、正式文件清单与路径，拒绝越界和符号链接。自动审查、自动写回、换人与等待重试复用同一套校验与写回冲突检查。写回暂存位于 `agents/.agentkit`，须与写入位置位于同一文件系统。移出的文件须与 `removed/` 位于同一文件系统。写回前应协调其他会直接改正式文件的程序。

## 离线测试

在工具包目录运行 `python3 -B -m unittest discover -s tests -v`。测试的 Codex 和 Antigravity 都是临时生成的假程序，HTTP 测试在内存中发送请求。可设置 `AGENTKIT_TEST_TMP` 为现有临时目录以保留用例现场。

# Branchout 使用说明

[项目首页](../README.md) · [实测方法](validation.md) · [沙盒及调度接口](backends.md)

**一句话理解**　从一条已经执行到某一步的编码轨迹中，保留当时的文件和对话，创建多个新的 agent 会话，各自尝试下一步。可以加提示，也可以只重采样。旧轨迹可以继续跑。

## 先跑一组实验

在 Linux 上准备好 Bash、Git、uv、Node.js 和 npm。进入项目根目录，首次安装需要联网。下面的示例全部使用本地脚本响应，无需 API key。

```bash
bash setup.sh
state="$(mktemp -d)"
./branchout.sh demo-batch --agent claude --store "$state" \
  --count 32 --parallel 4 --live-fork
./branchout.sh points --store "$state" parent
./branchout.sh trace --store "$state" parent --at 4
./branchout.sh verify --store "$state" branch-0001
cat "$state/batches/branch/report.json"
```

换成 `--agent codex` 可以测试另一个客户端。每次 demo 都需要一个新的空目录。`--count 32` 指总共生成 32 条，`--parallel 4` 指同一时间最多执行 4 条。父任务不占这 4 个名额。

## 第 4 步究竟保存了什么

在演示中，任务是修改 Requests 里负责计算请求体长度的 `super_len`。父任务先确认任务，随后创建并读取一个辅助文件。此时即将发出第 4 次模型请求。

| 内容 | 从第 4 次请求分叉时的处理 |
| --- | --- |
| 已经写入、尚未提交的 `requests/_wire.py` | 每个子分支都能看到 |
| 已经执行的两次工具调用和各自的返回值 | 放在对话前缀里，不再执行 |
| `requests/utils.py` | 恢复到父任务决定如何修改它之前的内容 |
| 父任务后来选择的错误编码 | 不进入子分支的前缀 |
| 给某个分支补充的一句提示 | 只发给该分支第一个逻辑请求。同一请求重试仍带提示，后续请求不重复注入 |
| 父进程、运行中的程序、打开的连接、推理 KV 缓存 | 都不恢复 |

因此 `--at 4` 代表**第 4 次模型生成之前**。它与第 4 个工具、第 4 条用户输入、文件的第 4 个 Git 提交都没有固定对应关系。父任务执行后续操作时，不必再把它回滚。子分支从已发布的旧检查点创建自己的工作区和会话。

`--live-fork` 的测试服务故意暂缓第 4 个响应，便于核对父任务还在运行且文件未动。普通 `start` 没有冻结父任务的按钮。实际使用可另开一个终端执行 `batch --wait 60`，等指定的点发布后立即创建子分支。

## 哪些能力已经验证

| 场景 | 当前状态 |
| --- | --- |
| Claude Code、Codex 在同一前缀并行分叉 | 两个客户端分别完成 32 条，实测并发峰值各为 4，每组含父任务共 33 个会话 |
| 中间干预与无提示对照 | 每组 16 条提示、16 条对照。脚本按提示选择正确或错误的编码。验证器记录提示组 16/16 通过，对照组 0/16 通过 |
| 分支上再分支、从结束点继续对话 | 两个客户端都已实跑 |
| 失败分支隔离、检查点损坏、提示寿命 | 有自动化回归测试。批次把执行失败、评分异常和测试不通过分开记录 |
| 本地工作区 | 默认每条分支独立目录。当前机器采用普通复制。支持 reflink 的 Linux 文件系统会尝试写时复制 |
| 真实容器快照 | 已接入 SPROUT 的 Podman/Btrfs 磁盘快照接口。已用模拟容器会话验证两个客户端的工具通路，尚未在真实容器宿主机上验收 |
| 原生 SPROUT 分支队列 | 用 PostgreSQL 验证了 32 个任务的提交、幂等重试和模拟 worker 领取。仅支持已有的 SPROUT 原生任务，不能调度本地 Claude Code/Codex 轨迹 |
| Harbor | 能读取 SPROUT 支持的任务字段。尚未接入完整的环境构建、trial、官方 verifier 或排行榜流程 |
| 训练 | 不接入 slime，不计算 advantage，不更新模型，不复现 GRAFT 训练流程 |

这里的 64 条是客户端与运行时测试。**脚本响应决定了分支改什么，真实代码测试决定了是否通过。** 结果不能推断付费模型表现、训练收益、生产环境吞吐或 32 路同时并发的稳定性。

## 用自己的模型和项目

使用独立的可信项目目录，准备流式模型端点和对应 API key。不要把 key 写在 URL、提示或命令参数中。客户端使用专用配置目录，不读取个人订阅的登录态。下面以 Codex 为例，`CODEX_MODEL` 和 `OPENAI_API_KEY` 由调用者在环境中设置。真实请求可能产生费用。

```bash
state="$(mktemp -d)"
api=https://api.openai.com/v1
./branchout.sh start --id base --store "$state" --repo /path/to/project \
  --agent codex --model "$CODEX_MODEL" --api-base "$api" --key-env OPENAI_API_KEY \
  --prompt 'Fix incorrect lengths for non-ASCII request bodies.'
./branchout.sh points --store "$state" base
```

使用 Claude Code 时改用 `--agent claude --model "$CLAUDE_MODEL" --api-base https://api.anthropic.com --key-env ANTHROPIC_API_KEY`。后续分支也传相同的端点和密钥环境变量名。

先从 `points` 确认想干预的请求编号。下面假设编号 4 已存在，示例中的评分命令应替换为项目的有效验证器。

```bash
./branchout.sh batch --store "$state" --from base --at 4 --id test-a \
  --count 4 --parallel 2 --api-base "$api" --key-env OPENAI_API_KEY \
  --hint 'Count the encoded bytes.' --hint '' \
  --hint 'Check the stream position.' --hint '' \
  --grade-argv '["python3","-m","pytest","-q"]'
./branchout.sh trace --store "$state" test-a-0001 --at 1
```

- 省略 `--hint` 可以做纯重采样。只传一个提示会应用于全部子分支。逐条指定时要与分支数一致，空字符串代表不加提示。相同前缀未必自动产生不同结果，取决于端点与采样配置。
- 单条分叉使用 `fork --from base --at 4 --hint '...'`。完成后开启新一轮使用 `fork --from test-a-0001 --at end --prompt '...'`。两者都需要 `--store` 和模型端点选项。
- `--check-argv` 在创建父任务时设置，供 agent 调用。`--grade-argv` 在每个子分支结束后另起一个最终状态副本评分，退出码 0 代表通过。两种命令都来自操作者，单次上限 60 秒。
- `--timeout` 默认 300 秒，按单条客户端计算。`--max-steps` 默认 40，计算不同的模型请求。批次内有分支执行失败或评分异常时退出码为 2。测试不通过属于正常评分结果。
- 两个客户端在本项目里使用受控的 MCP 工具集，包含列目录、读写文本、唯一替换和可选的固定检查命令。没有接入任意 Shell、任意插件、后台服务管理或任意历史会话导入。

## 哪些实验不需要进程内存快照

如果下一步只依赖文件和已记录的工具反馈，例如选另一处代码定位、换一种补丁、根据失败用例继续修复，决策点分叉就可以复用已做过的工作。它节省了重复的前缀工具操作。模型端仍可能重新处理整个上下文，快照本身也有成本。

如果关键状态只在 Python REPL、内存数据库、长驻进程或连接中，恢复文件后就可能得到不同的实验条件。可把必要状态落盘，或由每个分支显式初始化服务。需要从正在执行的命令中间精确暂停、恢复、分叉时，当前版本不适用。外部 API 的写入也不会因为分叉而撤销。

## 去哪里看结果

| 相对 `--store` 的路径 | 用途 |
| --- | --- |
| `runs/<id>/points/4.json` | 绑定当前文件快照、会话前缀、运行配置和请求编号 |
| `runs/<id>/prefix/4.json` | 不含本次额外提示的历史和请求配置 |
| `runs/<id>/events.jsonl` | SPROUT 事件日志，含分叉方式、工具结果及请求摘要 |
| `runs/<id>/workspace/` | 目录模式下的独立工作区。容器模式的代码在客体内 |
| `runs/<id>/grade.json` | 本次独立评分的退出码与截断输出 |
| `batches/<batch>/report.json` | 按输入顺序汇总的执行结果和评分状态 |
| `summary.json` | `demo-batch` 的核验摘要 |

**重要限制**　目录副本不能隔离不可信代码。项目测试可用宿主用户的权限运行。快照会包含未跟踪文件、被 Git 忽略的文件和仓库元数据，日志会保留提示、模型响应与客户端会话。请在可信的独立环境里使用，经检查后再向模型端点提供项目内容。不要公开运行目录。保留原始路径和客户端版本，以便后续分叉。大型仓库全树哈希、磁盘容量和 API 配额都需要另行测量。

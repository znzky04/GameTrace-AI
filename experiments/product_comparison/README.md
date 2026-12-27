# 固定规则说明能否替代模型解释

针对一次游戏服务版本排查，比较「已有规则命中 + 固定排查建议」和「相同规则命中 + 模型解释」。模型在规则选出的五例开发样本上各生成一次，使用生产客户端与同一组允许引用的事件。涉及重复发奖、库存、认证、匹配和版本异常，每类一例。这里测的是建议是否有用。故障召回率、实际省时以及线上推广价值需要不同的实验。

## 离线准备

在项目根目录运行。每次指定新的输出目录。

~~~powershell
.\.venv\Scripts\python.exe -B -m experiments.product_comparison.workflow prepare --output artifacts/product-pilot-offline-01
~~~

- `run.private.json` 保存原始五条规则模板和逐案状态。要看模板示例，可以在这个文件选择一个案例。承担盲审的人请在完成评分后再看该文件。
- `packet.json` 给审核者看同一组证据和仅用 X/Y 表示的回答。各例左右位置按固定顺序交错。仅当一对回答均成功时同时展示两者；离线准备时两栏都空。
- `reviews.json` 保存 10 个评分位置、内容 SHA-256 和待评状态；`initial-report.json` 给出覆盖数和未评项。空分母的比率为 null。
- `template-control.json` 单独保存「同一领取实例重试 + 次日正常领取」的自动执行记录。它列出正常、故障和修复版本每天的入账笔数，以及实际账本文件的哈希。五例的人工评分仍由评分人填写。
- `pilot-estimate.json` 根据五份实际请求体重算预留费用。2026-11-28 配置使用 deepseek-flash、json_object、高峰缓存未命中输入每百万 token 2 元、输出每百万 8 元，每例最多 1,000 输出 token。总输入 11,591 个序列化字节，按一字节预留一个输入 token，估算共 0.063182 元。这是计划值；执行后从 usage 按保守费率计算，精确实付仍以账户账单为准。[官方价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)

## 首批模型生成

下列命令适用于已经确认的模型、密钥来源、五条合成输入以及 0.15 元软上限。客户端优先读取进程环境中的 `GAMETRACE_LLM_API_KEY`，缺失时读取本项目根目录 `.env` 中的同名项。命令复用生产提示词与 JSON 结构，实验层只允许每个案例一笔 HTTP。任何需要二次请求的修复都会记录为该例失败。未知用量或网络故障触发账本停止，保留余下的未运行案例。

~~~powershell
.\.venv\Scripts\python.exe -B -m experiments.product_comparison.workflow live --confirm-live --config experiments/product_comparison/pilot_config.json --output artifacts/product-pilot-live-01
~~~

每笔实际请求的开始、完成或费用未知状态记在 `requests.jsonl`。每处理一例便写 `cases.jsonl`。进程中断后，优先核对这两份记录和供应商账单，重新运行会形成新的批次和费用。

## 评分

只看 `packet.json`。复制 `reviews.json` 为 `human-reviewed.json` 并保留所有位置和哈希。对照该例事件，给 X 和 Y 独立评分，未审位置的 `human` 保持 null。评分人可以在同一提交中审一条或多条。

| 维度 | 0 分 | 1 分 | 2 分 |
| --- | --- | --- | --- |
| evidence_support | 关键断言与证据冲突，或确定声称了未观察到的根因 | 主要现象正确，有未充分支持的解释或遗漏 | 所有关键事实都能定位到日志，不确定原因明确标记 |
| actionability | 建议无法指导排查或与故障无关 | 给出了方向，缺操作或预期结果 | 明确给出与这批证据相关、可执行且可判断成败的检查 |

在已审核位置填写 `human` 对象，格式见下表。评分的身份和主张拆分完整性由审核者声明。哈希用于识别内容被替换或版本错配。

| 字段 | 内容 |
| --- | --- |
| source / reviewer / reviewed_on | human、审核人标识、YYYY-MM-DD |
| evidence_support / actionability | 各自 0、1 或 2 的整数 |
| severe_unsupported / claims_complete | 是否断言了足以误导排查的严重无依据事实、是否已核对全部实质主张 |
| claims | 每个实质断言对应一个对象，填写 `quote`（回答的原文片段）、`verdict`（supported / unsupported / qualified_hypothesis）、`evidence_ids`（包内事件 ID 数组）和 `rationale`（依据）。有支持的主张至少引用一个事件 |
| rationale | 说明该回答在本案能帮忙确定什么、能采取哪一步、哪里仍需证据 |
| executions（可选） | 每个执行记录包含完整的建议原文 `suggestion`、`status`（not_run / passed / failed）。执行过的检查需填写项目内文件相对路径 `artifact` 和实际观察 `observation`。报告会计算该文件 SHA-256，也可提交预期哈希 `artifact_sha256` 予以核对 |

仅当确实运行给定操作后才填 passed 或 failed，分别表示观察符合或违反预期。遗漏的建议按 not_run 处理。证据不足的病因推测在 claims 中记录，质量评分和执行结果可以不同。

例如，在匹配超时场景，规则已指出请求超过 30 秒，给出了事件 ID，模板还提供 30,000 与 30,001 ms 的边界复测及预期结果。若模型只重述这些信息，两者均获同分即可。若模型声称「队列线程耗尽」，审核者需要在事件中找到依据，否则应记录为无依据断言。该示意没有给任何实际回答评分。

~~~powershell
.\.venv\Scripts\python.exe -B -m experiments.product_comparison.workflow report --run artifacts/product-pilot-live-01 --reviews artifacts/product-pilot-live-01/human-reviewed.json --output artifacts/product-pilot-live-01/reviewed-report-01.json
~~~

## 如何读结果

- 逐例看证据支持、可执行性和严重无依据断言变化。五对都有真实生成结果和人工评分后才给出本组的产品判断。任何一个维度退步或模型出现严重无依据断言，都保留固定模板。全部持平也保留模板。至少一例改善且无退化，才将模型列为在这些改善场景中的可选项。
- 逐例运行时间是模板生成或模型请求耗时。失败与未运行分开计数，人工无依据主张率的分母是该臂实际审核的主张总数。先看案例、分子与分母，再决定能否迁移到其他日志。五个熟悉的合成案例适用于具体产品取舍。
- 原有提示词 A/B 与人工裁判校准使用独立流程。此试验只使用开发案例和人工评分，不要求启动模型裁判。

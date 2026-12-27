# DeepEval × GameTrace：可选评测工程

当前工程版本 `gametrace-eval-v3`。历史 v2 的冻结清单保存在 `manifest.v2.json`，相应报告保存在原日期目录。v3 更新领取实例规则、JSON 对象模式的结构说明及调用费用保护，继续用原有五个开发输入哈希和十五份候选回答作离线一致性检查。
本目录不改变主程序的规则/Pydantic/证据校验。真实生成与裁判预算仍为 0。

已实现：15 回答离线适配、两维 0/1/2 rubric、人工逐主张审核导入、实际 SDK G-Eval 接口、
共享请求预算与日志、裁判缓存/重复评分、单变量配对 A/B、开发/保留集隔离及失败分析。
没有真实模型质量结果，实际人工标签仍为 0；数据与模型裁判都不是人工真值。

## 文件入口

| 文件 | 用途 |
| --- | --- |
| `baseline_inventory.md` | DE0 审计、数据流和复用决定 |
| `experiment_contract.md`、`manifest.json` | 版本、哈希、门槛和写入边界 |
| `rubric_v1.md`、`review_packet.md` | 标准与去除预设档位的候选回答 |
| `candidates.jsonl`、`human_review.jsonl` | AI 构造回答与空白人工评分；逐回答输出哈希绑定 |
| `authoring_key.json` | 本地撰写意图和草拟分数，未随仓库分发，不参与审核或裁判 |
| `offline.py` | 无 SDK/模型依赖的映射与确定性校验 |
| `reviews.py` | 审核人/日期、评分、原文片段、逐主张记录与覆盖校验 |
| `sdk.py`、`sdk_smoke.py` | 固定 DeepEval 4.3.1 G-Eval 与禁网替身验收 |
| `budget.py`、`workflow.py` | 请求账本、校准、版本缓存、A/B 和 Markdown/JSON 报告 |
| `split.json`、`holdout_cases.json` | 20 开发例、8 新合成保留例；不是外部独立数据 |
| `live_config.example.json`、`pending_run.json` | 当前零额度配置与待运行状态 |
| `requirements-sdk.lock.txt` | 本机 SDK 环境实际包版本快照 |

## 离线运行

从项目根目录执行，每次用一个新的结果目录；已有目录会拒绝覆盖。以下命令不调用模型。

```powershell
.\.venv\Scripts\python.exe -B -m experiments.deepeval_spike.offline --output artifacts/de1-packet-01
.\.venv\Scripts\python.exe -B -m experiments.deepeval_spike.workflow review --output artifacts/de1-review-01
.\.venv\Scripts\python.exe -B -m experiments.deepeval_spike.workflow calibrate --mode dry_run --output artifacts/de2-dry-01
.\.venv\Scripts\python.exe -B -m experiments.deepeval_spike.workflow calibrate --mode mock --output artifacts/de2-mock-01
.\.venv\Scripts\python.exe -B -m experiments.deepeval_spike.workflow ab --mode mock --split development --output artifacts/de3-mock-01
.\.venv\Scripts\python.exe -B -m experiments.deepeval_spike.workflow compare --run artifacts/de3-mock-01 --reviews artifacts/de3-mock-01/human_review.jsonl --output artifacts/de3-comparison-01
.\.venv\Scripts\python.exe -B -m experiments.deepeval_spike.workflow ab --mode dry_run --split holdout --output artifacts/de3-holdout-dry-01
.\.venv\Scripts\python.exe -B -m experiments.deepeval_spike.workflow estimate --output artifacts/de2-estimate-01
```

`mock` 故意给所有候选相同高分，包括严重错误，说明它只检查管道。
`calibrate` 保存全部 15 首评 + 5 重评；两维分开，失败不伪造为语义 0 分，报告完成率/覆盖率和分歧。
默认审核数据全 pending，因此一致率与 unsupported_claim_rate 为 null。A/B 也不会在 mock 下采用 B。

普通回归：项目原 `.venv` 中运行 `python -m pytest` 与 `python -m ruff check .`。
CI 另有 `semantic-contract` 任务，实际安装 SDK 后执行禁网替身检查；没有远端 Git/CI 已执行的证据。

## 可选 SDK 环境

已在 `experiments/deepeval_spike/.venv` 安装 4.3.1，未改主 `.venv`。
固定包快照见 lock 文件；重建时先在项目盘设置 TEMP/TMP，关闭 pip 缓存，余量至少 20 GiB，环境/临时文件合计限 3 GiB。

```powershell
.\experiments\deepeval_spike\.venv\Scripts\python.exe -B -m experiments.deepeval_spike.sdk_smoke
```

检查中阻止 socket 连接，使用实际 LLMTestCase 与两个 GEval；20 回答评价对应 40 次本地回调，0 网络请求。
两个维度使用显式 evaluation_steps 与 (0,0)/(1,1)/(2,2) rubric，SDK 归一化为 0/0.5/1 后还原为 0/1/2。
不调用默认供应商模型、不生成评分步骤、不使用 log-probability 路径。字段和接口来源见知识库来源笔记。

## 真实运行入口与外部门

以下是已实现的入口说明，当前未授权执行：

- 将配置模板复制到项目盘的本地实验目录，填固定 model/base_url、核实的输入/输出单价、来源/日期及具体额度/调用/时长上限；密钥只放指定环境变量。
- `calibrate --mode live --confirm-live --config <本地配置> --reviews <审核文件>` 要求真实人工审核完整；
  审核可在用户最后熟悉工程时补，工程交付不以编程练习为前提。
- `ab --mode live --confirm-live --config <配置> --calibration <已通过的真实校准 report.json>`
  核对模型、裁判配置与冻结契约。仅改变 A/B 的一条不确定性提示，模型/temperature/输出上限/输入保持一致。
- 保留集非 dry-run 要显式 `--open-holdout`，记录打开标记；一旦查看结果并调参，不能继续称其为未见保留集。
- `--cache <项目盘目录>` 可用于校准；缓存键含完整输入/输出、裁判配置、rubric 与 SDK 适配源码；5 个重复评分绕过缓存。

请求前检查预算、实际 HTTP 次数与墙钟；按每个生成、重试、格式修复与裁判请求计账。
请求日志在外部调用前落盘；完成后更新 usage/成本；未知 usage、失败费用未知、预算或调用上限触发停止。
金额仍是软上限，字节数预留是估算，不保证 tokenizer 或供应商最终计费精确封顶。
Ctrl+C 可停止本地进程，但不保证供应商已取消计费；保留 request_journal 中 started/unknown 条目，先核账再恢复。

每份 A/B 输出自动生成审核空表；审核导入会核对输出哈希、片段、证据和完整性声明。
比较报告列出每例 improved/unchanged/regressed/not_evaluated。只有真实结果、全部复核、无退化/新增严重错误且至少一项改善，
才给出 `candidate_B_with_manual_gate`；不会自动发布或替换主程序。

## 当前边界

- 代码和离线替身已能运行，真实供应商接口/模型质量/人工裁判一致性均未实测。
- 人工身份与 `claims_complete` 是审核者的声明，程序无法证明其真实性或证明一句未被遗漏。
- 规则发现、结构合法、引用存在、自然语言受支持是不同问题。类别已在 Prompt 内，不能把一致率当分类准确率。
- 合成小样本与同领域保留例不能支持生产可靠性或统计显著性结论。
- 所有报告 `is_publishable=false`，包括通过校准后的候选；人工发布决定仍需另行作出。

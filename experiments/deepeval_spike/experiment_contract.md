# EXP-DE-001 / gametrace-eval-v3

2026-11-28 更新。当前冻结版本同时记录 v2 的父清单哈希。v2 结果维持原有版本和日期。新产品实验采用独立的五例模板对照，先完成产品人工复核，再决定是否启动本目录的自动裁判校准。首批产品生成额度只用于这五例。

实施依据：项目外长期计划 `TOP5_PROJECT_LONG_TERM_PLAN.md` 第 1、2、7 节，2026-10-26 版本。
该计划完整读取；本文件只维护本项目实验，不改总控安排。

## 问题与门槛

问题：能否在不调用模型、不改业务层的情况下，将既有证据约束诊断映射为可追溯的回答级评价对象？
用户已取消独立练习/编程门，改为先完成 DE0–DE4 工程流程、最后熟悉。人工真值与真实模型结果仍不能由 AI 代填。
工程已实现与真实质量门通过分开；不因流程跑通宣称 DE2/DE3 效果已验证。

固定来源 `llm-diagnosis-v1`；5 个 pilot-dev-v1 案例，各 3 回答，版本为 answers-ai-v1。
选择：duplicate-reward-02-injection、inventory-inconsistency-01、auth-failure-spike-01、matchmaking-timeout-01、version-anomaly-01。
`manifest.json` 保存原始文件 SHA-256、逐例生产输入哈希、类别和开发集归属。
已有 20 个案例均参与过验证或调试，均归开发。另建 8 个新合成拓扑案例，见 split.json 与 holdout_cases.json；
它们未用模型评分，但对创作它们的 Agent 并不盲，不能称为外部独立真值。打开结果后不再作为后续调参的未见保留集。

## 字段映射

| 字段 | 来源及含义 |
| --- | --- |
| input | 与正式 `_build_prompt` 的用户输入 JSON 等价：任务、规则类别/标题、允许 ID、所选不可信事件；不混入评分或参考关键词 |
| actual_output | 候选 Diagnosis 的原始 JSON 文本，来源固定为 ai_constructed；不是实际模型生成 |
| retrieval_context | 按规则证据选出的事件 JSON；这里复用框架的证据字段，不意味着应用使用 RAG |
| expected_output | 本轮省略；AI 正例不能当人工真值 |
| metadata | case_id、来源、生产输入哈希、adapter_version；不含预设档位/分数/作者答案钥匙 |
| 人工评价 | 独立文件 human_review.jsonl，分数/断言判断/理由/审核人/日期，初始全部为空 |

脚手架复用 `load_llm_dataset`、`validate_llm_dataset`、`Diagnosis`。测试比较映射与正式 Prompt；不用框架重构客户端。
真实 ID 不证明语义支持；category_consistency 仅检查与给定规则类别一致。

## 校验与报告

- 15 个主候选都结构合法；正常/部分/严重错误档位仅是 AI 撰写意图，另存在 authoring_key.json。
- 格式坏、字段缺失、空输出、空白内容、越界 ID、未知案例和异常通过单独故障测试注入。
- 每行保留 ready/error 与原因；失败仍在 selected_answers 中。未裁判数显式等于所有选中对象。
- 语义分、人工裁判一致率、unsupported_claim_rate 全部 null；is_publishable=false。
- offline.py 只映射；workflow.py 的真实入口要求显式 live、完整模型/价格/预算配置。
  sdk.py 使用两个固定步骤的 GEval，要求恰好 4.3.1；共享账本覆盖每个实际 HTTP 请求。
- reviews.py 已实现人工写回校验；A/B 自动生成审核空表，比较入口按输出哈希绑定，未审核保持待定。
- 新结果必须写新目录，已有输出拒绝覆盖；冻结文件变动即失败，需先复核并升版本。

## 版本与可运行性

现有 Python 3.13.5、Pydantic 2.13.5。DeepEval 目标版本 4.3.1（PyPI 2026-10-16 上传、Python >=3.9,<4、Pydantic >=2.11.7,<3）。
官方字段和 wheel 源码已核对，SDK 已在实验 .venv 安装；实际 LLMTestCase/GEval 的禁网替身验证通过。
pyproject 新增可选 semantic 依赖，不改默认运行依赖或主 .venv。完整包版本见 requirements-sdk.lock.txt。
参考：[测试用例文档](https://deepeval.com/docs/evaluation-test-cases)、[4.3.1 元数据](https://pypi.org/pypi/deepeval/4.3.1/json)、[G-Eval](https://deepeval.com/docs/metrics-llm-evals)。

## 待真实运行的估算与条件

生成调用=0（复用固定构造回答）。15×2 + 重评5×2 = 40 次评分。
当前固定显式 evaluation_steps、自定义无 logprob 模型、无裁判重试的路径已用真实 SDK 证实为 40 次本地 generate 回调；
成功且无缓存时真实适配器每回调发一个 HTTP 请求，仍以账本而非理论数约束实际调用。总计划建议的 30 次不足覆盖本包。
开发集 A/B 为 40 次逻辑生成 + 80 次评分；生成器每次至多 4 个请求（含一次瞬态重试与一次格式修复的重试），
因此完整上界按 240 个 HTTP 请求规划，保留集另为 16×4+32=96。首轮不直接授权这一全部预算。

价格、裁判模型与 token 用量未知，不填虚假的人民币估价。公式为
sum(input_tokens × input_price + output_tokens × output_price) / 1,000,000，另计重试/修复。
`pending_run.json` 保存待定项。当前额度 0；真实人工内容和模型/价格/上限明确后，再一次性询问具体预算。
未知 usage/失败费用停止后续调用；保留响应后预算可能超支的限制，不能承诺硬封顶。

## 空间、停止与回退

仅写 D 盘本项目；SDK 安装在 experiments/deepeval_spike/.venv，临时文件在审计目录 install-tmp，关闭 pip 缓存，未下载模型。
新代码/数据/文档目标 <5 MiB，单次结果及裁判缓存各限 100 MiB；环境/临时文件合计限 3 GiB。
余量 <20 GiB 时停止新增。保留所有既有输出，不自动清理腾空间。
原文件哈希与定向备份：`artifacts/deepeval-20261026/before_manifest.json`、`before/`。
回退只恢复本轮清单里的既有文档并移除本轮新增文件，先核对其后是否有用户修改，禁止整目录递归清理。

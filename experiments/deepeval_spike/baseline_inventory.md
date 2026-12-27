# DE0 审计：2026-10-26

长期计划已完整读取，以第 2 节 DE0–DE5 为实施依据。当前请求修订为先完成工程、后熟悉，不设独立编程验收。
实际阶段门与工程状态分开记录：无真实裁判结果或人工标签，不能宣称 DE2/DE3 效果门已通过。

## 现状与复用

| 对象 | 当前证据 | 处理 |
| --- | --- | --- |
| Git | git status 返回非 Git 仓库；没有 .git | 不初始化；保存修改前哈希和定向备份 |
| Python | 3.13.5；主环境已有 Pydantic 2.13.5 | 复用；SDK 使用隔离环境 |
| 规则数据 | synthetic-v1：60 例，正常/已知/边界/对抗各 15 | 原 evaluate 命令保留，复跑结果另存 |
| 诊断数据 | llm-diagnosis-v1：20 例，五类各 4 | 复用 load/validate；所有来源例曾被验证/调试，均归开发 |
| 诊断链路 | llm.py 的结构化解析、一次格式修复、证据白名单；llm_evaluation.py 的失败分母和费用未知停止 | 不重构，不再实现一个替代主执行器 |
| 既有结果 | llm_summary.json 为 dry_run，模型指标全 null | 不把旧文件当真实结果；新记录写 artifacts/deepeval-20261026 |
| 新评测 | 五类各一案例 × 三候选，含一个日志注入案例 | manifest 固定 input_hash；15 回答是 AI 构造，人工评分 0 |
| SDK | DeepEval 4.3.1 已在实验 .venv 实际安装 | 实际 SDK 禁网替身检查通过；非模型质量 |

## 数据流与不同问题

```mermaid
flowchart TD
    A[JSONL 日志] --> B[parser / GameEvent 校验]
    B --> C[analyze_rules / 规则 Finding 与证据]
    C --> D[生成 Prompt 已给定规则类别]
    D --> E[可选模型解释]
    E --> F[Diagnosis Pydantic + 证据 ID 校验]
    F --> G[原 20 例评测器 / 自动弱代理与终态]
    F --> H[实验回答映射 / 两维语义裁判]
    H --> I[人工逐主张审核 / 校准 / 配对 A-B]
    E --> J[失败 / 跳过与费用账本]
    J --> G
    J --> I
```

规则检查“是否触发已知检测条件”；结构检查“输出是否满足契约”；语义检查“陈述是否被证据支持、建议是否能验证”。
三个问题不能互相替代。例如引用真实 dup-02-a，也不能证明“已获运营批准的双倍活动”。

正式 input 是规则摘要 + 允许证据 + 不可信事件。actual_output 是待评价的回答；reference evidence 是所供事件，
不是 AI 草拟参考答案；人工评价是独立的主张判断与理由。expected_output 本轮省略。

## 失败如何进入统计

| 对象 | 原执行器 | 新语义流程 |
| --- | --- | --- |
| 已请求且最终失败 | structured/category 等自动指标以 0 计入 attempted；保留 error_class | 保存 error，无语义分；保留选中分母，另报完成率与评分覆盖 |
| 预算阻止未发请求 | budget_skipped 单列，不算模型失败 | not_run 单列，仍可见；不伪造语义分 |
| dry-run | 模型分母 0、指标 null | 15 首评 + 5 重评均 not_run |
| 未人工审核 | unsupported_claim_rate=null | 审核覆盖/争议/缺行可见；完整后才算人工指标 |

category_consistency 是对 Prompt 已给类别的遵循，不是独立分类准确率。
引用合法与关键词命中也不证明根因可信。当前包中三个质量档位都能通过确定性检查，正是需要语义与人工层的原因。

## 版本与验证证据

版本、逐例 case ID/输入哈希、跨平台 LF 文本哈希均在 manifest.json；原始 SHA-256 在审计 before_manifest.json。
正式输入规范化 dataset_hash：`911f9953c2859606ad9a84624ce38f78cade06b4385f754fa06962106a7d2219`。
复跑记录、环境锁、测试日志和最终文件变更清单见根 HANDOFF.md 指向的 artifacts 目录。

初始 47 个测试通过；synthetic-v1 60/60；20/20 诊断案例 dry-run 通过，0 模型调用。
新完整流程的最终测试结果以 HANDOFF 和日志为准，不用旧测试数冒充最新验证。

## 决策

继续完成可选评测工程；保留业务基线。独立练习与掌握门按用户请求后置。
无预算/人工标签时停在可重跑的工程状态，真实模型质量、A/B 结论和掌握度保持未验证。

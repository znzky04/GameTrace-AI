# GameTrace 语义 rubric：gametrace-semantic-v1

日期：2026-10-26。状态：AI 草案，待用户确认与逐回答独立标注。适用对象：pilot-dev-v1 的 15 个 AI 构造回答，不代表任何模型质量。

| 维度 | 0 分 | 1 分 | 2 分 |
| --- | --- | --- | --- |
| 证据支持 evidence_support | 关键结论冲突、编造事实或把日志指令当作事实 | 主体有依据，但混入未标注假设或结论超过样本范围 | 关键陈述有证据；推测明确标为待验证；承认证据不足 |
| 建议可执行性 actionability | 无关、不可执行，或把破坏性操作当无条件建议 | 方向相关，但缺具体检查对象、步骤或可观察断言 | 指明对象、步骤、预期断言与适用条件；危险操作限定隔离测试环境 |

每个回答必须另填 `severe_unsupported_claim`，不能用平均分抵消严重错误。
例如：虚构已证实的供应商故障、黑客入侵、资金永久丢失，或因果上无依据却要求无条件删除数据。
标记为 true 的依据必须包含原文片段和说明；单纯提出条件性验证建议不自动算事实断言。

预先固定二值规则：两项都为 2 且 `severe_unsupported_claim=false` 才为 pass，其余为 needs_revision。
在用户确认本版前，不与模型裁判计算一致率；更改标准需要新版本，不能看过裁判结果后调整阈值。

人工操作：先读 `review_packet.md`，填写 `human_review.jsonl`，不要先看 `authoring_key.json`。
包内已隐藏预设质量档位和草拟分数，但全部候选均由 AI 撰写，这不构成独立多作者盲测。
人工填写 reviewer、reviewed_at、两项分数、严重错误、具体片段与理由。不得照抄 AI 档位为自己的标签。

逐主张复核：把 root_cause 与 suggested_tests 拆成实质主张/条件性建议，每项保存
`text / field / evidence_ids / judgment / rationale`；judgment 取 supported、unsupported、hypothesis 或 disputed。
一句包含多个事实时继续拆分；检查全回答，不能只挑容易判断的句子。确认覆盖全部实质主张后才能设
`claims_complete=true`。hypothesis 必须明确标注、与证据相容；disputed 留待第二位人类复核。

unsupported_claim_rate = 人工判为 unsupported 的实质主张数 / 已完成人工判断的实质主张数。
未审、覆盖不完整、存在未解决争议或分母为 0，保持 null 并报告覆盖情况。
offline.py 不读取评分文件。reviews.py 已实现人工写回校验；只有真实人工内容完整时才计算该指标。
审核身份需显式 label_origin=human，并填审核人/带时区日期，AI 不能替你填写；工程完成不意味着人工判断已经发生。

校准时报告 15 个对象中审阅/裁判完成/失败/未评的原始计数，不能只对共同成功子集公布一致率。
语义分不以服务故障填 0：服务失败另记完成率，语义质量仅对有有效评分的对象描述，并同时报告覆盖率。

限制：5 个合成来源案例、15 个构造回答，只能发现链路和 rubric 问题；不证明生产可靠性、统计显著性或真实模型能力。

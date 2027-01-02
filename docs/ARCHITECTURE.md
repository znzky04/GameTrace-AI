# GameTrace AI 架构

## 每日奖励回归

`gametrace.lab` 用独立 Settings 建立测试台，`lab_web` 负责同源执行、并发互斥和历史导出。浏览器或 CLI 触发 `reward_runner.execute`。控制器与奖励 FastAPI 应用在同一进程的不同线程中运行，以回环 TCP 通信。MySQL 和 Locust 各有独立进程。服务写入 InnoDB，判定器通过另一个连接池读取已提交状态。新报告保留计划、请求、事件、SQL 明细、故障控制和按用例配对的结果。见[控制条件与依赖边界](REWARD_LAB.md)。

批量执行通过 `plan_mode` 选择反例对照或完整复验，每次使用新库。版本 2 报告记录计划和压测开关。`candidate_summary` 汇总修复证据，`verify_report` 另行重算实验对照。手动局使用 `lab_runtime.LabRuntime` 持有的独立临时库，`reward_sandbox.Sandbox` 为每个操作保留 SQL 快照，只有新玩家开局时重置步骤。服务关闭时按奖励进程内线程、连接池、MySQL 的顺序释放资源。

`GET /api/v1/lab/sandbox` 读取最近快照，同源 POST 以 reset 和 build 开局，后续携带 action 与 player_id。互斥或旧玩家返回 409。出现无法确认的提交时销毁会话。手动 JSONL 可以通过日志页的原有上传接口单独分析，仅含服务事件。手动 JSON 包含查账结果，不接受为批量报告。`POST /api/v1/lab/verify` 在内存中核验用户选择的批量报告，`GET /api/v1/lab/reports/{id}?html=true` 仅在核验通过后打包离线页面。

### 手动局回放

`POST /api/v1/lab/sandbox/replay` 只接收形如 `{"actions":["claim","retry"]}` 的 JSON，限 512 字节，沿用回环、同源和单写锁。无效序列返回 422，忙时返回 409，执行中断返回 503 并释放本次资源。手动局的单步接口仍限 256 字节。

`sandbox_replay.timeline` 与手动局共用动作可用条件。回放在单独的临时库内为两版创建新玩家。业务判定要求每天只入账一次 100 金币。触发核验另行检查故障版是否确实出现预置错额或双发，检查重发标识、步骤时钟、事件归属、事务和响应。即使账本已经显示失败，也要继续验证服务事件。只有两边证据齐全、故障出现且修复版通过时才给出 VERIFIED。

## 离线日志分析

GameTrace 在单个本地 Web 进程中处理离线游戏服务日志。一次上传建立一个带版本号的 run。Python 服务识别已知异常，浏览器可以打开证据、比较版本并导出报告。奖励回放与产品对照都能从 CLI 单独运行。

```mermaid
flowchart TD
    A["Web 表单或 API 上传 JSONL"] --> B["Pydantic 逐行校验"]
    B --> C["SQLite 保存 run 与事件"]
    C --> D["五类确定性规则"]
    D --> E["Finding、业务指纹与事件引用"]
    E --> F["时间线、人工反馈、版本比较、报告"]
    E --> G["可选模型解释"]
    G --> H["缓存查询与 HTTP 请求计费"]
    H --> I["Diagnosis Schema 与证据 ID 校验"]
    I --> F
```

## 输入、规则与实例

`schemas.py` 定义 `GameEvent`、`Finding`、`Diagnosis` 等契约。`parser.py` 对 UTF-8、带时区时间、事件 ID 去重、字段、文件大小和事件数做校验，接受后按时间与 ID 排序。任意坏行使整批返回 HTTP 422，错误含行号；通过验证才写入 `runs/events`。`api.py` 提供 FastAPI 路由、请求标识和健康检查，Jinja2 渲染页面。

| 规则 | 检测与实例身份 |
| --- | --- |
| 重复发奖 | 同一玩家、任务与有效 `claim_instance_id` 下出现至少两个不同的成功流水 `entry_id`。缺少权益或流水身份标记为证据不足，同一流水的重复上报不累计。 |
| 库存扣减无提交 | 在给定日志窗口里，出现 `inventory_debit` 的请求缺少 `inventory_commit`，按请求 ID 关联。日志截断也可能触发，需核查完整链路。 |
| 认证失败突增 | 单次 run 的认证事件达到最小样本量且失败比例触发阈值，使用固定的全局实例键。 |
| 匹配超时 | 达到规则筛选条件且等待超过 30,000 ms 的请求，按玩家与请求 ID 归组。每组最多引用时间最早的 12 条事件，缺少 wait_ms 时引用实际使用的 latency_ms。 |
| 发布版本不符 | 将事件的版本与 run 声明版本比较，把不符事件汇总为 run 范围的一个异常实例。 |

`fingerprints.py` 把规则 ID 与规则定义的业务键编码为 SHA-256。事件 ID、标题和记录主键有各自用途。对两个分析完成的 run 取指纹集合差集与交集，分别得到 candidate_only、baseline_only、observed_both。日志比较固定返回 INCONCLUSIVE。请求 ID 参与实例键时，跨版本对齐依赖测试数据使用可关联的请求身份。部分事件缺领取实例的混合日志可能漏报。旧数据缺少权益标记时只产生警告。当前入口使用 log_analysis.py，rules.py 保留旧冻结实验。[奖励回放与兼容说明](../examples/reward_replay/README.md)

## 持久化、反馈与比较

`repository.py` 以 SQLAlchemy 管理 SQLite。重复分析按业务指纹复用已有 Finding ID。新旧证据相同可保留审核状态，证据改变则清除旧诊断并恢复待审。旧数据库的指纹列可增量补齐；早期无指纹的行使用规则、类别和标题兼容匹配。比较时在一次数据库查询读取两个 run 及其 findings。匹配超时另行读取原事件解析旧指纹，玩家或请求号无法唯一确认时不跨版本合并。重新分析旧的重复超时记录可能只保留其中一个链接，证据变化后须重新审核。`service.py` 只允许 `completed` 和 `degraded` 参与比较，已上传、分析中和失败的运行不能被当作零异常；不满足条件时 API 返回 409。

同一 Web 进程在等待模型时仍拒绝对同一 run 再次发起并发分析。SQLite 与进程内协调适用于当前本地使用场景，多进程部署的并发控制需要单独设计和测试。

## 可选模型与费用

`llm.py` 只发送规则发现、允许引用的事件 ID 和相关事件，事件内容标作不可信数据。OpenAI 兼容客户端请求结构化 `Diagnosis`，检查引用是否属于允许集合，支持受限的 HTTP 重试与一次格式修复。模型故障时规则结果仍可用于排查。Schema 与白名单能拒绝坏结构及越界引用，语句内容是否得到日志支持需逐主张审核。

`metering.py` 在发出实际 HTTP 请求前，用 SQLite 事务登记 `started` 并按请求字节数、最大输出和显式单价估算预留。每次发起的重试或修复有独立记录。收到完整用量后以配置费率算出费用；缺用量和响应中断可能留下 `cost_unknown`，进程中断也可能留下 `started`。存在未定费用时后续请求停止，需核对供应商账单。默认额度为 0，配置通过 `GAMETRACE_` 环境变量读取。缓存在业务侧复用结构化诊断，实际账单仍以供应商为准。

重新分析时移除旧版诊断展示值，保留独立缓存和未变证据的审核状态。只有当前缓存键命中或新生成通过校验才展示模型诊断。计量层先登记可确认的用量再检查成功响应中的消息结构，异常时保留规则证据并降级。冻结评测中的模型解析器、旧规则和数据集保持原样。

## 验证入口

| 入口 | 输出与适用问题 |
| --- | --- |
| `python -m gametrace.reward_replay --output <目录>` | 受控的两日奖励模拟、账本、可上传日志与真实规则比较报告。只能从模拟器内部核对示例金额与日志差异。 |
| `python -m gametrace.cli evaluate --output <文件>` | 60 个固定合成用例的规则与校验指标。[评测定义](EVALUATION_PLAN.md) |
| `src/gametrace/rule_template.py` 和 `experiments/product_comparison/` | 给同一规则输入生成固定排查说明，与模型解释做五例产品对照；记录失败、未审和逐例得失。[实验说明](../experiments/product_comparison/README.md) |
| `experiments/deepeval_spike/` | 单独验证模型裁判、人类评分校准与提示词配对比较；版本、冻结数据和保留集的打开条件见实验契约。[实验说明](../experiments/deepeval_spike/README.md) |
| `tests/`、浏览器与运行记录 | 检查 API、持久化、比较状态、请求计费、界面链路。最新执行结果和未验证项见项目交接。[当前证据](../README.md) |

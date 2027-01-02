# GameTrace 每日奖励回归实验

一名玩家看到领奖请求超时，又点了一次。服务端可能已经入账。测试人员需要找到第一次提交的时间点，数清这份权益到底发了几笔，再确认第二天仍能正常领取。测试台把触发步骤、HTTP 结果、系统事件和查账结果放在一起，供测试与后端共同复核。

[首次自测](SELF_TEST.md) · [反例对照](demo/controls.html) · [完整复验](demo/complete.html) · [90 秒演示](DEMO_GUIDE.md) · [本轮实测](../README.md)

## 在 Windows 上使用

仓库包含源码与合成报告。首次运行请先完成下方的环境重建。

双击工程根目录的 [Start-GameTrace.cmd](../Start-GameTrace.cmd)，会在空闲回环端口自动打开测试台。手动页可单独操作领奖、重试、换日、读超时、双连接并发、回滚和错额。主页面可切换「反例对照」「完整复验」并决定是否压测。双击上述 HTML 也能查看五个视图并下载 JSON，离线页面不会发起测试。固定端口的备用启动命令如下。

~~~powershell
# 在克隆后的仓库根目录运行
.\scripts\reward_lab.ps1 serve
~~~

在浏览器打开 [本机测试台](http://127.0.0.1:8765/lab)。点击「执行测试」会从头创建临时库，完成后自动切换到新报告。成功接受返回 202，同一进程同时发起第二次执行返回 409。如果出现执行失败，已有报告仍可读。运行下方 run 命令查看具体错误。离开时按一次 Ctrl+C 并等待进程退出。只看历史可以用 view。使用其他端口时给 serve 加上 `-Port 8766`。

~~~powershell
.\scripts\reward_lab.ps1 view
.\scripts\reward_lab.ps1 run -Functional
.\scripts\reward_lab.ps1 run
.\scripts\reward_lab.ps1 test
.\scripts\reward_lab.ps1 verify -Report .\docs\demo\controls.json
~~~

加 `-Complete` 会在 run 时补齐 GT011–GT013，serve 时默认选择完整复验，verify 时要求文件属于完整复验。serve 加 `-Functional` 后页面不可启用压测。启动器与脚本默认读取 `artifacts/self-test-20261222/reports/`。可用 `.\scripts\reward_lab.ps1 view -ReportDirectory .\artifacts\route-b-20261222\reports` 打开使用 Python CLI 在该工作区生成的历史。Python CLI 的 `--reports` 参数可以单独指定目录，缺省仍用工作区下的 reports。

上面五行是独立命令。第一行启动只读视图，第二行仅执行 45 组功能验证，第三行再包含 16 轮并发，第四行启动临时 MySQL 运行全部 pytest，最后一行无需启动服务即可重新判定一份已下载报告。仅功能报告在 verify 时也要传 `-Functional`。run 和 verify 遇到实验对照结果不符时会以非零状态退出。故障版出现预设失败是实验成功的必要条件。**命令成功不代表候选版本可以上线。**

### 在另一台电脑重建

按以下路径准备独立的运行环境后即可双击启动器。重建时使用 Python 3.13、项目源码、独立虚拟环境和可用的 MySQL 8.4 Server 二进制目录。保持原来的 bin、share、lib 相对结构。下例从仓库根目录运行，先把官方 Windows ZIP 解压到 `artifacts/route-b-20261222/mysql84`。这里的操作不会启动或安装系统数据库服务。

~~~powershell
$work = 'artifacts/route-b-20261222'
New-Item -ItemType Directory -Force -Path "$work/tmp" | Out-Null
python -m venv "$work/labenv"
$python = "$work/labenv/Scripts/python.exe"
& $python -m pip install -e ".[dev]" -r requirements-lab.txt
& $python -m pip check
$server = "$work/mysql84/mysql-8.4.13.1-winx64/bin/mysqld.exe"
& $python -m gametrace.lab test --workspace $work --mysqld $server
& $python -m gametrace.lab run --workspace $work --mysqld $server
& $python -m gametrace.lab serve --workspace $work --mysqld $server --open-browser
~~~

- [手动 CI 配置](../.github/workflows/reward-lab.yml) 包含本次使用的下载地址和 SHA-256。先核验签名和哈希。该工作流仅在手动触发时运行，分别执行仅功能的反例对照与包含负载的完整复验。只做了本地校验，远端尚未执行。开发依赖外，PyMySQL 的 rsa 选项用于本机 MySQL 认证，Locust 在子进程生成短时并发。使用独立依赖文件以保留旧评测冻结清单。
- 运行 `python -m gametrace.lab_export 输入.json 输出.html` 可打包新的离线页面。使用已安装工程的解释器。导出前校验对照和证据，目标已存在时拒绝覆盖。页面包含玩家和事件的完整合成数据，只应向合适的读者展示。
- `python scripts/lab_browser.py --workspace artifacts/route-b-20261222 --output artifacts/browser-check --mysqld <可执行文件>` 使用已安装 Edge 验证两种计划、压测切换、手动操作、事件重导入、并发拒绝、历史切换、篡改副本、下载和离线视图。输出应为新目录，可用 `--reports` 指定历史。省略 mysqld 仅验证已有的最近报告。脚本使用桌面浏览器模拟 390 像素宽度。

## 双版本动作回放

手动页可选择本局动作或载入不超过 2 MiB 的本局、双版 JSON。浏览器只把动作数组发给本机。服务重新检查 1 至 20 步的顺序、可用状态与日历，固定从 2026 年 12 月 22 日开始，每天请求时钟为北京时间 09:00。故障版和修复版各用一名新玩家，使用同一份临时库，回放结束即释放。原手动局使用另一份库。

| 回放结果 | 能说明什么 |
|---|---|
| VERIFIED | 按预设方式复现多发或错额，修复版在相同动作下通过，且两边逐步证据完整 |
| NO_FAILURE | 两版没有复现可比较的账务异常，例如只领一次 |
| INCONCLUSIVE | 缺少证据、身份不符、时钟或触发条件未满足，不能确认修复 |
| FAILED | 修复版仍有失败，需要逐步复核 |

首次分歧比较每一步的余额与累计流水笔数。回放导出含完整双局明细。再次载入会用当前服务重新执行，无历史文件真实性背书。离线报告核验入口只接受批量报告。此功能仅覆盖七种领奖动作，不能证明任意游戏缺陷已修复。

批量核验额外检查活动结束的准确瞬间、同一请求重发与并发的时刻一致性、重试的时间顺序，以及跨功能和压测玩家的领取号、流水号唯一性。旧报告未保存的生成列可省略，提供时必须与构建相符。v1 和 v2 报告继续按原实验预期核对。

## 一次测试如何执行

1. [lab.py](../src/gametrace/lab.py) 关闭模型配置，日志分析页使用内存 SQLite，关闭服务后该页的上传数据消失。原有 `gametrace.cli serve` 仍使用其独立持久化配置，默认不开放实验执行。
2. [lab_mysql.py](../src/gametrace/lab_mysql.py) 初始化新数据目录、随机端口与临时凭据。只监听回环地址，校验实际 datadir 后才交给测试。Windows 下对中文路径临时分配一个可用盘符，退出时解除。磁盘可用空间小于 20 GiB 时拒绝启动。临时库在正常结束、测试失败或正常中断后清理。进程被强杀或系统断电可能留下临时目录或映射，恢复时须先核对所属进程和目标路径。
3. [reward_api.py](../src/gametrace/reward_api.py) 是独立 FastAPI 应用，通过单独 Uvicorn 线程和本机 TCP 提供服务。每个用例和构建创建新玩家。测试时钟、构建和故障参数均可控。三种构建共用一份源码，正常版与修复版共用正确实现。它们是受控模式，不能当作三个独立部署。事件来自进程内缓冲区，采集器可以人为重报或丢弃事件。
4. [reward_runner.py](../src/gametrace/reward_runner.py) 用 HTTPX 真实发请求。另一个连接池在只读事务中查询 players、wallets、reward_claims、wallet_ledger。查账与服务使用同一物理库，不通过服务的查询 API 做断言。独立性来自预先写明的业务规格、不同读取通道和逐笔匹配。两者仍共享表结构与实验作者。
5. [reward_checks.py](../src/gametrace/reward_checks.py) 的 judge 对所有构建都要求每份权益 100 金币。先确认计划和动作是否完整，再逐日查账，最后核对响应与服务事件。已查实的账务异常即使缺日志仍可判失败。trigger_verified 另行验证故障是否按预定方式发生。对比使用用例 ID 和触发条件，不能拿随机生成的玩家 ID 硬配。
6. [reward_acceptance.py](../src/gametrace/reward_acceptance.py) 用预先列出的异常名单、计数、对照组与负载规格复核 JSON，还会重算判定。离线复核依赖保存的证据与当前判定代码，不能证明文件来源真实，也不能重新访问已销毁的 MySQL。要独立重现，重新执行或手工按下文查账。
7. [lab_web.py](../src/gametrace/lab_web.py) 按新 ID 原子保存文件。仅回环地址可读，POST 要求同源 JSON。运行接口接受空对象或 `plan_mode`、`load_enabled`，只接收预设计划和布尔开关。核验接口只在本机重算，拒绝重复键和非有限数字。最多显示最近 10 份，单份上限 4 MiB，目录总计 100 MiB，满后拒绝写入。互斥范围仅当前进程。实验只适合本机单用户使用，勿用公网隧道或多 worker 运行。

8. [lab_runtime.py](../src/gametrace/lab_runtime.py) 在手动首次开局时创建另一个临时库。[reward_sandbox.py](../src/gametrace/reward_sandbox.py) 逐步收集 HTTP、服务事件和独立 SQL 快照。手动和批量共用一把执行锁，读取只返回上次已完成的快照。前 50 局复用数据库，每局更换玩家，下一局重建库。发生无法确认提交的异常时废弃该会话，退出服务时释放资源。

## 两种计划与报告核验

版本 2 的 JSON 用 `plan_mode` 标识 controls 或 complete，用 `load_enabled` 标识本轮是否必须提供 16 组压测证据。前一种故意保留 GT011–GT013 的缺口，后一种使用新玩家真实重跑全套，包括领取、重试与服务事件。GT014 的重报和故障版的故障注入在两种计划中都保留。版本 1 仅按旧对照复核，不补造结论。

`candidate` 评估修复版。业务断言失败为 FAIL，计划或证据不全为 HOLD，覆盖且通过所选检查为 PASS。另一个独立问题是整场预设实验能否通过核验。程序会重算各用例、配对、汇总、负载对账和合成评分。即使修复版是 HOLD，反例按预期生效也可以通过实验核验。网页只在报告通过核验时展示候选结论并允许下载离线 HTML。详见[正反操作](SELF_TEST.md)。

## 业务约定和可证伪的预期

UTC+8 每日 04:00 刷新。活动日从 2026-12-01 起，至 2027-01-01 前结束。注册余额 1,000，每位玩家每天同一活动最多发放一次 100。请求号标记一次尝试，可因重发被复用。权益由玩家、活动、活动日确定。claim_id 是领取记录，entry_id 是钱包流水，event_id 是事件。一个流水可以被重复上报。

| 用例 | 输入或控制 | 应核对的结果 |
|---|---|---|
| GT001 | 单次领取 | 余额 1,100，领取与流水各一 |
| GT002 / GT003 | 同请求号重发 / 换号重试 | 同一权益只入账一笔，重试返回原流水和增量 0 |
| GT004 | 12 月 23 日 03:59:59 和 04:00:00 | 两日各一笔，余额 1,200 |
| GT005 / GT006 | 未注册 / 活动结束时刻 | 分别 404、409，前者不创建孤立玩家，后者余额不变 |
| GT007 | 钱包更新后中断 | 事务内 1,100，503 后独立查得 1,000，领取和流水均空 |
| GT008 | 提交后延迟返回 1 秒，客户端读超时 300 ms，再换号 | 重试前独立读到第一笔，重试后仍只有这笔 |
| GT009 | 用屏障让两个连接都先读到未领取 | 两个连接 ID、两次 prior_seen=false。修复版一个 posted，一个 unique_conflict |
| GT010 | 当日换号重试后次日再领 | 首日一次，次日一次，总增量 200 |
| GT011 / GT012 | 反例对照省略全部领取 / 省略重试 | 都是 NOT_COVERED，即使第二个余额正确。完整复验各执行两次请求 |
| GT013 | 对照执行后丢日志，完整复验保留日志 | 对照余额正确仍为 INCONCLUSIVE，补齐后 PASSED |
| GT014 | 新事件号重报同一流水 | 两个事件，一笔流水，未触发重复告警 |
| GT015 | 故障版单笔发 150 | 简单 SQL 查重无命中，金额断言失败 |

正常和修复模式先读已有入账，必要时在同一 InnoDB 事务中写领取、余额、流水。最终保护来自 `(player_id, activity_id, game_day, guard_key)` 唯一索引。正确模式 guard_key 为 1。故障模式跳过提前返回并让 guard_key 为 NULL，故意允许重复写入。两个事务同时通过预读时，失败方遇到目标唯一键冲突会先回滚，再用新事务读取胜者流水。其他数据库异常不会被当成成功重试。此设计用于可控故障，不能把构建开关、玩家时钟或旁路索引开放给游戏客户端。

## 脱离页面核验

先写下预测再看 JSON。示例直接由 PowerShell 读取原始字段，绕过网页和 Python 判定器。对 GT008，核对首个请求号等于重试前流水的请求号，再看最终不同流水数。对 GT009，检查连接是否确实不同。

~~~powershell
$r = Get-Content -LiteralPath .\docs\demo\controls.json -Raw -Encoding UTF8 | ConvertFrom-Json
$r.cases | Where-Object { $_.id -eq 'GT008' } | ForEach-Object {
    $_.build
    $_.requests | Select-Object request_id, status
    $_.committed_before_retry.ledger | Select-Object entry_id, request_id, amount
    $_.ledger | Select-Object entry_id, request_id, amount
}
$r.cases | Where-Object { $_.id -eq 'GT009' } | ForEach-Object {
    $_.build
    $_.events.attributes | Select-Object connection_id, prior_seen, decision
}
~~~

只查重的对照 SQL 如下。执行器实际按本批玩家 ID 限定范围，避免把负载数据混进功能结果。该 SQL 可以发现双发，无法识别单笔金额错、完全没跑、少重试或采集失败。给 SQL 加上规格、计划和观测表也能做这些判断，平台的价值在于自动执行、保存证据和复验。

~~~sql
SELECT player_id, activity_id, game_day, COUNT(DISTINCT entry_id) AS postings
FROM wallet_ledger
GROUP BY player_id, activity_id, game_day
HAVING COUNT(DISTINCT entry_id) > 1;
~~~

## 实例评测和短时并发

[reward_score.py](../src/gametrace/reward_score.py) 先写出每名玩家每个活动日的真实入账序列与日志投影，再生成请求号和事件。三名玩家两天组成六个基础场景，换身份及顺序运行六批。每批有三份真实双发，一份缺权益字段。用批次、玩家、活动和活动日做多重集合匹配，错人、重复预测分别影响误报和漏报。精确率为 TP / (TP + FP)，召回率为 TP / (TP + FN)，空分母返回空值。SQL 基线在内存 SQLite 读取同一投影，不能借用更完整的 MySQL 真值。弃判提示与漏报可重叠。

[reward_perf.py](../src/gametrace/reward_perf.py) 先建新玩家并核对初值，再由独立 [Locust 子进程](../src/gametrace/reward_load.py) 对故障版和修复版各执行 1、10、50、100 个虚拟用户。每轮每人连续发两次，独立权益每人一个玩家，同一权益整轮仅一个玩家。每次完整实验 16 轮、1,288 次请求、330 个负载玩家。HTTP 失败、成功响应字段异常和 SQL 异常玩家分别统计。多发量为逐玩家超出 100 的正差之和。P50、P95 取该轮排序后的向上取整秩，请求/秒为请求数除以该轮墙钟时间，不含注册和事后 SQL。固定先后顺序、短时突发、客户端与服务同机、连接池和冷启动都会影响结果，不据此宣称性能优化百分比。

## 失败记录和恢复

首次 MySQL 在中文目录启动失败，随后采用临时盘符。首次旧版隔离测试因相对样例缺失失败，补齐两个只读样例后重跑。首次只读浏览器检查遇到异步载入竞态，改为等待历史 ID。离线导出最初对小数序列化过度敏感，改用原始 JSON 下载并复核数值。原日志页旧接口的 resolved、persistent、new 已改名，调用方需按 [架构说明](ARCHITECTURE.md) 更新。

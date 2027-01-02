# GameTrace AI

🚧 **Work in Progress · 开发中**

GameTrace AI 是一个面向游戏服务端业务的自动化测试与日志分析实验项目。目前已实现每日奖励回归测试、并发测试和异常场景模拟。项目采用 AI 辅助开发，正在进行个人复验与测试方案完善。现阶段实验基于本地模拟业务。

用每日签到领取金币的场景，检查超时重试、并发请求和事务回滚后，玩家的钱包是否正确。

**Python · FastAPI · MySQL / InnoDB · pytest · Locust · Playwright**

[自测手册](docs/SELF_TEST.md) · [环境与设计](docs/REWARD_LAB.md) · [架构](docs/ARCHITECTURE.md) · [演示步骤](docs/DEMO_GUIDE.md)

## 一个可以复现的故障

新玩家有 1,000 金币，每个活动日只能领取一次 100。先领取，再重发同一请求。故障版两次都返回 HTTP 200，当日产生两笔不同的流水，余额达到 1,200。修复版返回原流水，余额保持 1,100。

![故障版手动重发，钱包多入账 100 金币](docs/demo/duplicate.png)

## 双版本回放

在手动页点击「回放故障版与修复版」，两个新玩家按相同动作重跑。第 2 步出现首次账务分歧。也可载入旧局或双版 JSON，只取动作。原手动局保留。两个版本是同一测试服务的受控模式。组合测试不代表自动游戏探索或线上验收。

![相同动作下两版逐步查账](docs/demo/paired-replay.png)

## 直接查看实验

下载本仓库后，用浏览器打开任一 HTML 文件即可离线切换五个视图。选 GT008 看客户端读超时前后的流水，选 GT009 看两个数据库连接同时读到未领取后的处理。

| 计划 | 修复版观察 | 证据 |
| --- | --- | --- |
| 反例对照 HOLD | 12 项通过，2 项未覆盖，1 项证据不足。6 个失败场景已核实修复 | [离线 HTML](docs/demo/controls.html) · [原始 JSON](docs/demo/controls.json) · [总览](docs/demo/overview.png) · [压测视图示例](docs/demo/load.png) |
| 完整复验 PASS | 重新执行 15 个场景，修复版全部通过。故障版的 8 个失败场景均完成同条件复验 | [离线 HTML](docs/demo/complete.html) · [原始 JSON](docs/demo/complete.json) |

2026 年 12 月 22 日的本机完整复验包含 16 轮短时负载、1,288 次领奖请求。其中 100 个虚拟用户各请求两次、共享一份权益时，两版均为 0 次 HTTP 失败。故障版入账 200 笔，超发 19,900 金币，修复版入账 1 笔，超发 0。玩家、时钟和故障为合成输入，使用真实回环 HTTP 和临时 MySQL。三个版本是同一测试服务的受控模式，结果仅适用于本次实验。

## 运行

使用 Python 3.13，在仓库根目录创建虚拟环境并安装开发依赖。以下命令适用于 Windows PowerShell。

~~~powershell
python -m venv .venv
$python = ".\.venv\Scripts\python.exe"
& $python -m pip install -e ".[dev]"
& $python -m pytest
& $python -m gametrace.lab verify --complete --report docs/demo/complete.json
& $python -m gametrace.lab serve --open-browser
~~~

上述命令支持离线测试、报告核验和本机只读测试台。没有临时 MySQL 时，相关集成用例会跳过。要看已附的报告，直接打开 HTML 或在测试台选择「核验本地 JSON」。

要实际运行手动领奖、回归和负载测试，请按[环境重建步骤](docs/REWARD_LAB.md#在另一台电脑重建)准备 MySQL 8.4 和实验依赖，再运行 [Start-GameTrace.cmd](Start-GameTrace.cmd)。仓库不含本机虚拟环境、数据库和 MySQL 安装包。

## 如何判断问题是否修复

- [奖励服务](src/gametrace/reward_api.py) 用玩家、活动、活动日定义权益，通过事务和唯一约束处理并发。
- [测试执行器](src/gametrace/reward_runner.py) 发出 HTTP 请求，[判定器](src/gametrace/reward_checks.py) 从独立连接查账，并核对触发条件、响应与事件。
- [报告核验](src/gametrace/reward_acceptance.py) 重算记录与预设实验是否一致。漏跑场景或缺失证据时仍需补测。
- [日志分析](src/gametrace/log_analysis.py) 可单独导入[故障版](docs/demo/bad-retry.jsonl)和[修复版](docs/demo/fixed-retry.jsonl)的事件。只有日志时，无法据告警消失确认修复。

奖励回归无需模型密钥。可选的[模型评测实验](experiments/deepeval_spike/README.md)与账务判定分开，真实模型效果和人工盲审尚未验证。

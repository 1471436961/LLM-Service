# 自测记录

## CPU 接口

- 2026-11-17 首次仅推送工作流，尚无 setup.sh。[运行 44078563019](https://github.com/1471436961/LLM-Service/actions/runs/44078563019) 在 CPU 接口检查步骤失败。本地首轮公开诊断也在校验仓库名称和提交 SHA 时退出，没有逐项报告。
- 2026-12-12 提交 `cd7ef7dd8c2a974f0d6cb40132cd07200ca7ea36` 增加真实网关、账本、启动脚本和本地检查入口。从 Git 读取完整提交和远端名称，拒绝重用已有输出路径。[Actions 48922579409](https://github.com/1471436961/LLM-Service/actions/runs/48922579409) 和 [本机子进程检查](cpu-soft-local.json) 均为 pass 18、missing 0、invalid 0、blocked 0。[下载的原始报告](actions-48922579409/report.json) 覆盖 setup 合同和接口，控制台检查只验证匿名页面。
- 2026-12-12 提交 `2735ef8b62d07c0a45e92f070f2bab37391ff80f` 添加集成测试、GPU 实验和压测入口。[Actions 48923739989](https://github.com/1471436961/LLM-Service/actions/runs/48923739989) 的 report.json 同样为 pass 18、missing 0、invalid 0、blocked 0。

## 单独的服务回归

以下结果对应 `2735ef8b62d07c0a45e92f070f2bab37391ff80f`。Linux 测试使用 WSL Ubuntu 24.04 和官方 CPU fixture，除了上游模型，路由、鉴权、配额、账本和管理 API 与正式模式共用。

| 自测 | 实测与证据 |
| --- | --- |
| Windows Python 3.12.13，python -m unittest discover -s tests -v | 5/5，4.772 秒。队列满、排队超时、取消竞争、模拟模型 Agent 两次调用与幂等、SSE 拆包与截断、执行超时。[受控首段时间线](sse-timeline.json) |
| 两用户、四把 key、权限、轮换、撤销、过期与停用 | HTTP 套件的 01–04 通过。另在临时 DATA_DIR 和本项目日志中扫描了本次探针签发的原文，未命中 |
| 普通 JSON 与 SSE、幂等、预占、共享限额与调价 | 05–08、11 通过。每次 500 微美元，20 路同幂等键为 1×200 和 19×409。调价后两笔合计 1300，充值重试只入账一次。[9 项 HTTP 结果](control-plane-mock.json) |
| 受控在途与主动断开 | 仅够一次预占时，保持首个 SSE 在途，另外 19 次均返回 402。补余额后换 key 仍受并发限制。客户端断开使同 RID 的上游 abort 获确认，活动数与排队数归零，后续请求成功 |
| SIGKILL 恢复 | 在真实监听进程上分别注入两次中断。未取得 usage 时 13.295 秒恢复，费用为 null，释放预占并保留审计。已取得最终 usage 时 10.571 秒恢复并扣 500 微美元，重复 setup 后余额一致。[Linux 运行记录](linux-contract.json) |
| 启停 | 该次已缓存 CPU 依赖，首次启动 10.856 秒，重跑 0.366 秒，监听 PID 一致，停止后外置 fixture 存活。此前首次安装依赖的调试轮为 171.266 秒，重跑 0.418 秒，该轮后续断言失败 |

初版集成脚本在取首段后丢弃迭代器，导致 HTTP 连接提前关闭，后续并发断言失败。延长上游延迟后复测仍超时。保留迭代器后通过了并发检查。最初恢复探针还遗漏 include_usage，无法观察到计费事件，现已明确请求该事件并重跑。

[HTTP 套件](control-plane-mock.json) 的 skipped 9、10 在独立 Linux 进程测试中覆盖，场景 12 仍需 Daytona。当前未验证真实 SGLang 启动、真实 Agent 推理、完整控制台交互、控制端 15 项独立凭据审计、GPU 部署门槛、性能、机制实验或正式得分。CPU 测试通过仅表示上述对应检查成功。

## 压测工具校验

2026-12-12 下载并核验公开工具包 9 个文件的 SHA-256，原始 acceptance.json 与任务书内的 JSON 解析后相等。三个 Bash 入口均通过 bash -n，Python 源码通过 compileall。新增的 test_benchmark.py 用人工构造的边界输入验证阈值比较逻辑，2/2 通过。检查覆盖空门槛、未独立确认、缺失计时以及 47/48 的正确率。上述输入仅用于软件回归测试。

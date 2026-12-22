# 自测记录

## 2026-12-22 验证结论

Daytona RTX 4090 的服务源码为 [28b0b2f4685efb34e9ff7e4341c8d1d0041d431c](https://github.com/1471436961/LLM-Service/tree/28b0b2f4685efb34e9ff7e4341c8d1d0041d431c)。证据与辅助测试随后提交。正式评测未提交，平台 15 项凭据检查、隐藏 Agent 任务、正式性能及人工评分待确认。以下均为练习结果。

| 阶段 | 实测结果 | 证据 |
| --- | --- | --- |
| CPU 复查 | GitHub Actions 18/18，缺失、无效和阻塞均为 0。Windows 单元回归 7/7，4.655 秒。Git Bash 对三个 shell 入口执行 bash -n 均退出 0 | [Actions](https://github.com/1471436961/LLM-Service/actions/runs/51088925061) · [报告](actions-51088925061/report.json) |
| 管理页面 | 本机隔离 Chrome 与 CPU fixture。创建用户、调限额、充值、签发、轮换、停用、恢复、分页、调价、撤销和退出均通过。21 次推理分两页显示，合计 10,500 微美元 | [浏览器实测](console.json) · [用例](../tests/console.cjs) |
| 重新部署 | 全新 clone、空 HF_HOME、新虚拟环境、同机 pip 和内核缓存可用，设置 HF_HUB_DISABLE_XET=1。baseline 从 setup 到就绪 230.81 秒，复用 1.01 秒，管理进程 PID 和启动时钟一致 | [重建记录](daytona-v5/rebuild.txt) |
| 配置切换 | 原工作副本修复后有依赖与模型缓存，baseline 25.14 秒，复用 1.01 秒，切换 optimized 46.31 秒，复用 1.01 秒 | [baseline](daytona-v5/baseline-setup.txt) · [optimized](daytona-v5/optimized-setup.txt) · [复用](daytona-v5/optimized-reuse.txt) |
| API 与 SSE | 两套 profile 公开 check 的 health、models、auth、nonstream、stream 均通过。optimized 小测并发 4，16/16 正确。单 token 的 OK 请求 TPOT 为 null | [baseline](daytona-v5/baseline-check.json) · [optimized](daytona-v5/sse-check.json) · [小测](daytona-v5/sse-bench.json) |
| 真实用户与 Agent | live 的 01–04 和 12 全通过。两租户四把 key 归属正确，列表脱敏，旧 key 401、新 key 200、历史保留，过期和撤销 401、停用 403。Agent 经两个模型子调用完成订单查询，父账为零，子账汇总核对成功 | [live 报告](daytona-v5/control-plane-live.json) |
| 突发与断连 | 另有三个并发 Agent 各两次调用，答案全对。单条 SSE 第三个内容事件后断连，取消获确认。100 路突发达到 32 活动和 64 排队，4 条返回 429 和 Retry-After 1，客户端取消余下 96 条。取消后 417.762 ms 观测到引擎和网关无在途及排队，恢复请求完整结束 | [运行记录](daytona-v5/runtime.json) |
| 未知用量 | 上述取消中 33 条已送引擎，释放计算名额后保留 307,098 微美元预占。停止并重启原工作副本，33 条均转为已审计的未知用量，费用 null，预占清零。再重跑账本与 HTTP 余额均为 998,041,634 微美元，无重复扣费 | [恢复前后对照](daytona-v5/recovery.json) |
| 性能与机制 | baseline 与 optimized 各 384 条，另有各 48 条预热。optimized 成功 384，正确 382，四个目标组满足三个。KV 12、Prefix 96、Attention 18 条均完成本地复核 | [性能表与实验分析](../docs/performance.md) · [数据与图表](daytona-v5) |

### 排障与复现范围

最初部署基于 `abc836ff477346f314d2dc87b36d8d58af19332d`。缺少 Python.h 导致 Triton 编译失败。手动验证开发包后又发现引擎 /health 返回 200 用时约 1.001 秒，网关原先 1 秒超时误报 503。已在启动器增加固定开发包的校验与隔离解压，将引擎探测超时改为 3 秒，外层改为 5 秒。失败尝试没有计作首次成功。修复后先在原工作副本应用两处文件差异并启动，随后逐文件及 Git tree 比对确认与上述 28b0b2f 完整提交相同。[原父提交](daytona-v5/baseline-parent-before-patch.txt)和[实测代码](daytona-v5/commit.txt)均保留。冷启动复测直接检出完整服务提交。

本次按步骤调用项目脚本和校验过的公开工具，在两次 serving_benchmark.py 之外执行接口及容量检查。测量用的内存采样与运行探针后来整理进 benchmarks 和 scripts，更新后的整合脚本仅做过语法检查。离线 audit.py 已重算全部 16 组汇总、逐条核对答案并验证 24 对输入。公开压测通过与否不代表平台验收。

管理页面测试使用项目 CPU 环境、已校验的 .runtime/tools/credential_fixture.py、Node、playwright-core 1.56.1 和 Chrome。用 npm 安装到 .runtime/browser 后，令 NODE_PATH 指向该目录下的 node_modules，TEST_PYTHON 指向 CPU 环境解释器，运行 `node tests/console.cjs`。本次 WSL 虚拟磁盘路径不可用，未重跑下文旧版 Linux 故障注入。此前对应提交的记录单独保留。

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

[HTTP 套件](control-plane-mock.json) 的 skipped 9、10 在独立 Linux 进程测试中覆盖。场景 12 后续在 Daytona 单独验证。CPU 测试通过仅表示上述对应检查成功。

## 压测工具校验

2026-12-12 下载并核验公开工具包 9 个文件的 SHA-256，原始 acceptance.json 与任务书内的 JSON 解析后相等。三个 Bash 入口均通过 bash -n，Python 源码通过 compileall。新增的 test_benchmark.py 用人工构造的边界输入验证阈值比较逻辑，2/2 通过。检查覆盖空门槛、未独立确认、缺失计时以及 47/48 的正确率。上述输入仅用于软件回归测试。

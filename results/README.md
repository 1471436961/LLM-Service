# 验证记录

## 2026-12-23 首次正式评测与修复

首次正式提交为 [e1d7e468bebac57bc54051b01d4de688de6af0f3](https://github.com/1471436961/LLM-Service/tree/e1d7e468bebac57bc54051b01d4de688de6af0f3)。平台 llm-lab/5.0 自动部分 **81/95**，人工部分 5 分待确认。optimized 384/384 请求成功且正确，性能四组通过，Agent 10/10，重建、接口及 Prefix 均获满分。下表列出自动部分的全部失分。分值仅对应首次提交。

| 评分项 | 首次结果 | 修复及本地验证 |
| --- | --- | --- |
| 密钥生命周期 | 0/5，普通用户传入其他租户 ID 获得 200 | 原响应仍按凭据限定范围。修复前复现 6 种未拒绝的查询，修复后均为 403。预占时复核轮换和过期，已获准的 Agent 只允许原租户、原密钥继续记子账。 |
| 计量计费 | 0/5，CPU 组通过，真实服务报 KeyError，平台未提供键名 | 本地复现缺少 available_micro_usd。补齐可用余额、明细未释放预占及价格历史 items。SSE 和普通响应按请求 ID 与两种账本逐笔对账，调价时仍使用预占时的版本。线上异常的准确原因待确认。 |
| KV | 8/10，数值正确性证据未通过 | 发现旧实现将预填充当作第一步，遗漏最后一个续写 token。修复后比较全部 32 步，逐位置保存最大绝对误差。旧版练习数据不能证明正式运行时的实际误差。 |
| Attention | 8/10，执行与溯源未通过 | 旧版用 synthetic 填写模型和 revision。按[公开参考版本](https://github.com/mrvgao/agentist-llm-reference/tree/9961c0503c2eb3fa702794ef9281dd88f96d9456)区分服务环境与合成输入，增加 trace 校验值。平台未说明具体失败字段。 |

### 修复工作区测试

- Windows Python 3.12.13，`python -m unittest discover -s tests -v` 最终 17/17 通过，47.997 秒。另装 PyTorch 2.9.1 与 Transformers 4.57.1，离线使用随机初始化的两层 Qwen2，分别验证 128/512 长度、缓存输入序列、完整重算序列、末位偏差、top-1 不同及非有限值。没有加载正式权重。
- 使用校验过的 credential_fixture.py 和临时 SQLite 库运行 `scripts/check_control_plane.py --suite mock`，独立连续三轮均为 10/10。两名用户各 100 输入、50 输出，各扣 500 微美元。调价测试累计 1,300 微美元。编号 09、10、12 未由此套件执行。
- 并发预占在联测中曾失败一次。追加 20 轮，每轮新租户初始余额 500 微美元，20 个线程同时请求。独立执行正常，和模型回归同跑时出现 20 个 200、377 个 402、3 个预占前的 504。CPU 外部模拟引擎的分词 HTTP 并发限制为 4，保留 3 秒超时，不改变 SGLang 本地分词。相同联测再跑 400 次，20 个 200、380 个 402、零超时，逐租户检查均为 1 条账目、费用 500、预占归零。最终 mock 套件再次 10/10。
- 本次 Chrome 159.0.8154.59 隔离测试通过。21 笔账分为 20 和 1 两页，合计 10,500 微美元。轮换后旧密钥 401，用户停用 403，恢复 200，撤销 401。
- 离线检查历史练习数据的 12、18、96 个分组键，6 份 profiler trace 可解压解析，算子与后端对应。历史数据未改写。新的 1.5B FP32 数值、FlashAttention、7B SGLang 真实对账、GPU 性能和平台得分均待复测。此次未再次提交正式评测。

## 2026-12-22 验证结论

Daytona RTX 4090 的服务源码为 [28b0b2f4685efb34e9ff7e4341c8d1d0041d431c](https://github.com/1471436961/LLM-Service/tree/28b0b2f4685efb34e9ff7e4341c8d1d0041d431c)。证据与辅助测试随后提交。以下均为当时的练习结果。旧版隔离检查仅核对返回数据归属，未要求越权查询返回 403。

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

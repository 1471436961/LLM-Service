# 实施与验收索引

起点（2026-11-17）：工作目录只有任务书与协作契约，没有既有 Git 元数据、服务、测试或运行证据。任务书记录的参考提交与验收运行仅用于核对版本和门槛。

| 需求 | 模块 | 验证方式 | 阶段 |
| --- | --- | --- | --- |
| CPU 软评测 | .github/workflows/llm-soft.yml | GitHub-hosted Ubuntu，固定 SHA，下载校验 3 个工具，上传 18 项报告 | 1 |
| 启停与隔离 | setup.sh、server/supervisor.py、依赖锁 | 外置 fixture、真实网关 PID、同配复用、退出与故障恢复 | 2、3 |
| HTTP 与 SSE | server/app.py、server/engine.py、server/admission.py | 鉴权、协议、首段提前到达、截断、429、超时、同 RID 取消 | 2、3 |
| 多用户与密钥轮换 | control_plane、console、migrations | 4 个 key / 2 租户、写权限、存储、轮换、撤销、到期、停用 | 2、3 |
| 用量、价格、配额、恢复 | control_plane、configs/pricing.json | 100/50=500、20 路并发、幂等、价格版本、两个崩溃窗口 | 2、3 |
| 模型工具往返 | agent、/agent/run | CPU 校验无效请求，GPU 测规划和回答、父子账本 | 2、3 |
| SGLang 与连续批处理 | configs、server/supervisor.py、benchmarks | 固定 7B BF16，baseline/optimized 的 768 个测量请求 | 3 |
| KV / Radix / FlashAttention | experiments | 12 条 KV、96 条 Prefix、18 条 Attention 矩阵及脱敏原始证据 | 3 |
| 可提交交付 | README、docs/performance.md、results | 公开 clone、完整 40 位 SHA、目录核对、证据对应提交 | 4 |

1. 安装原版 CPU 工作流并审阅权限、固定提交、工具校验与产物。
2. 实现真实网关、排队、账本与管理界面。使用外置 CPU fixture 完成诊断并记录结果。逐项核对本地公开诊断和 GitHub Actions。
3. 在用户已经申请的 Daytona RTX 4090 上验证 setup、SGLang、SSE、两租户与 Agent，然后运行同负载 performance matrix 和三个机制实验。
4. 核对 README、结果、公开 GitHub 目录和完整 SHA。官方评测、未执行的自动检查及缺失门槛按真实状态登记。

快照版本 daytona-4090-v5-confirmed-5e2971c9 有四组已冻结门槛。本项目的实测结果见 results 目录及性能说明。

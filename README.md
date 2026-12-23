# LLM Service

面向单机 Daytona RTX 4090 的多租户推理网关。使用 OpenAI 兼容接口、SGLang 和 SQLite 实验账本。服务合同 `llm-lab/1.0`，管理合同 `credential-service/1`。当前验证范围见 [测试记录](results/README.md)、[实施与验收索引](docs/implementation.md) 与 [性能说明](docs/performance.md)。

## 从指定提交启动

使用 Linux x86_64、Python 3.12（含 venv）、Git、C/C++ 工具链、CUDA 工具链和可用 NVIDIA 驱动。运行目录需要可写。Daytona Ubuntu 24.04 精简镜像若缺少 Python.h，启动器下载固定版本的 Ubuntu 开发包，验证 SHA-256 后用 dpkg-deb 解压到 .runtime，编译时通过 CPATH 引入，无需 sudo。网关和引擎只监听回环地址。已申请的 Daytona 环境中执行下列命令，将 SHA 换成要复现的完整提交。

```bash
git clone https://github.com/1471436961/LLM-Service.git
cd LLM-Service
git checkout --detach "$COMMIT_SHA"
export HOST=127.0.0.1 PORT=8000 DATA_DIR="$PWD/.data"
export MODEL_ID=Qwen/Qwen2.5-7B-Instruct
export MODEL_REVISION=a09a35458c702b33eeacc393d103063234e8bc28
# 仅在独立练习实例首次初始化时生成。平台已注入时直接使用原值。
export API_KEY="${API_KEY:-$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')}"
export ADMIN_API_KEY="${ADMIN_API_KEY:-$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')}"
export KEY_HASH_SECRET="${KEY_HASH_SECRET:-$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')}"
BENCH_PROFILE=baseline bash setup.sh
curl -fsS http://127.0.0.1:8000/healthz
BENCH_PROFILE=optimized bash setup.sh
```

同一数据目录须复用私密环境中的密钥，尤其是 HMAC 用的 `KEY_HASH_SECRET`。上面的 shell 临时变量随会话结束而丢失。使用平台提供的 `HF_HOME` 或 Hugging Face 默认缓存。模型和 tokenizer 均使用固定 revision。SGLang 首次启动可能下载权重并编译算子。GPU 环境安装于 `.venv-gpu`，使用任务书[参考版本的 Linux 版本清单](https://github.com/mrvgao/agentist-llm-reference/blob/9961c0503c2eb3fa702794ef9281dd88f96d9456/requirements-native-linux-py312.lock)。缓存条件、失败原因与重试时间见[测试记录](results/README.md)。

执行 `bash setup.sh --stop` 停止本目录管理的进程组。启动锁防止并发重建，进程记录包括 Linux 引导 ID、PID 和启动时钟。相同配置和源码、进程存活且健康时复用实例。变更 profile 时先停止旧进程组再启动。不要让两个网关同时写同一个 DATA_DIR，当前恢复协议假定单网关独占该目录。数据库保留在 DATA_DIR，沙箱销毁后本机数据随之丢失。

## 接口与运维

从 SSH 隧道访问网关。匿名 `GET /healthz` 只有在引擎健康且模型 ID 匹配时才返回 200。匿名 `GET /console` 提供管理登录页，管理员凭据保留在当前页面内存。没有同时配置管理员凭据和摘要 secret 时管理接口关闭。用普通 Bearer key 调用以下接口。

| 方法与路径 | 行为 |
| --- | --- |
| GET /info、/v1/models | 模型身份、运行 profile、引擎版本与配置、模型列表 |
| POST /v1/chat/completions | 支持非流式 JSON、SSE、stream_options.include_usage、JSON 对象生成模式 |
| GET /v1/usage | 只允许 cursor 和 limit（1–500），身份来自凭据。指定 tenant_id、user_id 等其他参数返回 403。跨租户筛选仅限管理员使用 /admin/usage |
| POST /agent/run | task 与 tool_data.orders 输入，模型规划、lookup_order 白名单查询、模型最终回答。父账费用为零，子账独立计费 |
| GET /metrics | 当前 active、queued、峰值、总排队及处理毫秒数、完成、取消、拒绝、超时、失败和上游确认取消次数。进程重启清零。GPU 采样为整卡 MiB，采集不可用时为 null |

```bash
.venv-gpu/bin/python - <<'PY'
import os, httpx
with httpx.Client(base_url="http://127.0.0.1:" + os.environ.get("PORT","8000"),
                  headers={"Authorization":"Bearer " + os.environ["API_KEY"]}, timeout=60) as api:
    model = api.get("/info").raise_for_status().json()["model_id"]
    payload = {"model":model,"messages":[{"role":"user","content":"Explain KV caching in eight sentences."}],
               "max_tokens":256,"temperature":0,"stream":True,"stream_options":{"include_usage":True}}
    with api.stream("POST","/v1/chat/completions",json=payload) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if line: print(line,flush=True)
PY
```

管理员使用独立 Bearer 凭据操作 `/admin/tenants`、`/admin/tenants/{id}`、`/admin/tenants/{id}/keys`、`/admin/tenants/{id}/credits`、`/admin/keys/{id}/rotate` 和 `/admin/keys/{id}/revoke`。定价使用 GET/PUT `/admin/pricing`。用量按 `tenant_id`、UTC `from`（含）和 `to`（不含）筛选，`limit` 与 `cursor` 分页。审计入口 `/admin/audit`。运行 `.venv-gpu/bin/python scripts/seed_demo.py` 创建 Alice 与 Bob，之后在控制台签发独立密钥。

- 生成密钥使用 32 个随机字节。原文在签发或零宽限轮换时显示一次。数据库保存 HMAC-SHA256 和掩码。轮换事务同时撤销旧凭据，已获准请求仍按原 key_id 记账。API_KEY 对应普通 benchmark 租户。
- 输入按含聊天模板的 token 数预占，输出按 max_tokens 预占。每次调用冻结价格版本。SQLite WAL 和 BEGIN IMMEDIATE 串行化额度检查与预占，真实 usage 到达就先持久化。结束时事务扣实际费用、释放差额并更新按天、模型、租户、密钥的汇总表。初始实验单价为输入 2、输出 6 微美元/token。缓存命中另记。
- 预占事务会复核密钥。已准入的 Agent 及其同租户、同密钥的子调用可继续执行。租户账单中 `available_micro_usd` 等于余额减去未释放预占。完成后明细的 `reserved_micro_usd` 归零。用响应头 `X-Request-ID` 找到账目，再按 `pricing_version` 从 `GET /admin/pricing` 的 `items` 查原单价。版本由新到旧排列，顶层保留当前价格。
- 充值要求 Idempotency-Key。同租户、路由、幂等键下相同生成请求只执行一次，重复或冲突返回 409。缺失可信用量的中断保留预占与 pending_reconciliation。确认旧进程终止后，重启扫描账目，已有用量仅结算一次，未知用量用 credit_adjustment 释放并留存 null。
- 401 检查密钥状态，403 检查租户或管理配置，402 检查余额及累计额度，429 检查 Retry-After、RPM、并发和队列，503 检查引擎，504 检查等待与执行超时。流中错误通过 error 事件返回，不附成功结束标记。排障查看本地 `.runtime/gateway.log`、`.runtime/engine.log` 与网关请求 ID。发布前只选取脱敏证据。

## CPU 复现

默认分支的 [Actions 工作流](.github/workflows/llm-soft.yml) 在 push 时启动。手动执行须指定已推送的完整 SHA。下载对应运行的 llm-soft-report。CPU 环境只安装 requirements.lock，使用外部 ENGINE_BASE_URL 提供的模型 fixture。设置与上文相同的私密环境变量、独立 DATA_DIR 和 ENGINE_BASE_URL 后，执行 `bash setup.sh --contract-test`，网关就绪时生成 DATA_DIR/gateway.pid。fixture 由外部控制端维护。

以下命令在无人使用的独立 Linux 工作副本执行。它们使用临时数据库和临时凭据，最后两个脚本各自启动和关闭自己的测试进程。Linux 集成脚本会两次强制中断自己创建的网关。测试目录应与 GPU 服务分开。

```bash
python3 -m venv .runtime/test
.runtime/test/bin/python -m pip install -r requirements.lock
mkdir -p .runtime/tools results
for file in credential_fixture.py soft_check.py; do
  curl -fsSL "https://agentist.org/lab/llm-lab/soft/$file" -o ".runtime/tools/$file"
done
.runtime/test/bin/python -m unittest discover -s tests -v
.runtime/test/bin/python tests/run_soft_local.py --tools .runtime/tools --out .runtime/check.json
.runtime/test/bin/python tests/linux_contract.py .runtime/tools/credential_fixture.py
```

已有独立 CPU 服务也可直接执行 `.venv-cpu/bin/python scripts/check_control_plane.py --base-url http://127.0.0.1:8000 --suite mock --out results/control-plane-mock.json`。mock 套件会变更实验价格后恢复单价，并停用它创建的测试用户。live 套件要求真实 SGLang，使用 `.venv-gpu/bin/python` 和 `--suite live --out results/control-plane-live.json`。状态按实际检查及 skipped 字段读取。

新增的 KV 回放测试会在缺少 PyTorch 或 Transformers 时明确跳过。在已安装项目 GPU 依赖的环境执行 `.venv-gpu/bin/python -m unittest discover -s tests -p test_experiments.py -v` 可用 CPU 上随机初始化的小型 Qwen2 验证回放，无需下载模型。正式记录和修复后复测范围见[测试记录](results/README.md)。

## GPU 验证

在独占的练习机上运行 `bash benchmarks/run.sh`。脚本刷新官方公开工具、校验哈希，执行 baseline 与 optimized 以及独立接口和两租户检查。验证时保持同一组环境密钥。压测输出目录中保留每轮输入、测量和预热行、整卡及进程显存采样、统计表和图。复查已有压测数据可以运行下列命令，第二步使用已安装的压测客户端依赖。

```bash
tools=$(python3 benchmarks/fetch_tools.py)
PYTHONPATH="$tools" .runtime/bench/bin/python benchmarks/audit.py results/daytona-v5
```

在空闲的 optimized 服务上用 `.venv-gpu/bin/python scripts/check_gpu_runtime.py --out results/runtime-new.json` 检查流式时间线、并发 Agent、客户端断连、突发过载和恢复。它会向本机两个回环端口发请求，断开未完成的连接。该测试会产生待对账预占，只适用于隔离实验数据。随后按[性能说明](docs/performance.md)运行三项独立实验，实验会停止本项目服务。需要恢复时复用原有密钥和数据目录，重新运行 setup。

## 目录对应

`server/` 负责 HTTP、准入、SSE、指标、引擎适配和进程管理。管理路由在 `control_plane/api.py`，密钥、预占、配额、结算和恢复集中于 `control_plane/storage.py`。其余依次为 `migrations/` 数据库迁移、`console/` 管理页面、`configs/` 双 profile 和定价、`agent/` 工具调用、`scripts/` 租户与自测、`tests/` CPU 回归、`benchmarks/` 公开工具及分析、`experiments/` 三项机制实验、`results/` 可追溯证据。GPU 命令和门槛见 [性能说明](docs/performance.md)。

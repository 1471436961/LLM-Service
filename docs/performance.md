# 推理与性能验证

## 配置和测量

任务书固定 RTX 4090、Qwen/Qwen2.5-7B-Instruct、BF16、revision `a09a35458c702b33eeacc393d103063234e8bc28`、上下文 4096 和 V5 编号记录 JSON 抽取。服务转发 response_format，temperature=0，sampling_defaults=openai，repetition_penalty=1，top_p=1，top_k=-1。

| 配置 | 在途 / 排队上限 | 引擎最大运行数 | KV token 预算 | 前缀缓存 | 注意力 | CUDA graph |
| --- | --- | --- | --- | --- | --- | --- |
| baseline | 24 / 48 | 1 | 8192 | 关 | triton | 关 |
| optimized | 32 / 64 | 32 | 16384 | 开 | flashinfer | 开 |

网关将获准请求立即送入引擎。SGLang 在迭代间移出完成的序列、加入新序列，连续批处理可分摊权重读取成本。更大的批次可能延长单次解码，并增加 KV 压力。两组同时改变了调度、预算、内核和前缀配置，整体差值不能单独归因于某个开关。

在已有 GPU 环境按 README 设置环境变量后执行 `bash benchmarks/run.sh`。该脚本取回并逐项校验公开工具，独立安装任务书的客户端版本，按相同 seed 运行两套 profile，保留鉴权、限额、计费，最后运行 SSE 自测和 live 自测。默认端口为 8000。输出在 results/serving-UTC时间，包括原始请求、独立预热记录、输入、版本、各组汇总、comparison.json 和图表。识别官方版本用 [工具清单](https://agentist.org/lab/llm-lab/tools-manifest.json) 中的 acceptance.json SHA-256 `d5cd2fdc90056e710cf741ac1eec4c5b042ea3818d505e4a3975697f1df9241f`。

两种输入长度 512/1024 包含聊天模板，输出上限 96/384。C=1/4/8/16 各 3 轮，每轮 16 次，两个 profile 共 768 条测量。正确性核对字段类型、值与数组顺序。吞吐只累计正确且成功响应的可见输出 token，以客户端独立分词数除整组时间。失败保留在成功率、正确率、SLO 分母。联合满足三项时延上限且成功正确的请求数除测量时间得到 goodput。

SSE 两端都要以流模式读写。事件与网络包的分界不同，上游、中间代理和客户端均可能缓冲。用单调时钟从请求发出计至首个非空内容得到 TTFT，至完整结束得到 E2E。至少两个内容事件且输出 N>1 时，TPOT 用首末内容时间差除以 N−1。事件间距只反映块到达时间。记录分组 p50/p95，并查看每组失败及有效样本数。

## V5 冻结要求与状态

版本 daytona-4090-v5-confirmed-5e2971c9。所有目标组均要求 SLO 比例 ≥0.95、成功率和正确率分别 ≥0.99，即每组 48/48 正确成功。八项须同时满足。

| 负载与 C | 有效 token/s 下限 | TTFT p95 ms 上限 | TPOT p95 ms/token 上限 | E2E p95 ms 上限 | goodput 请求/s 下限 | 本项目实测 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| short 8 | 71 | 1780 | 35 | 2350 | 3.67 | 待确认 |
| short 16 | 128 | 1830 | 40 | 2600 | 6.63 | 待确认 |
| long 8 | 254 | 1870 | 29 | 8900 | 0.95 | 待确认 |
| long 16 | 485 | 2070 | 30 | 9350 | 1.81 | 待确认 |

## 独立实验

先完成服务与 Agent 检查。实验入口会停止本工程网关及引擎以释放显存。每次使用新的空输出目录。失败时查看 manifest.complete、退出状态和原始行。可在实验结束后重跑 setup 恢复服务。

```bash
bash experiments/run.sh --case kv --out results/gpu-01/kv
bash experiments/run.sh --case prefix --out results/gpu-01/prefix
bash experiments/run.sh --case attention --out results/gpu-01/attention
```

- KV Cache 复用每层已算的 K/V。每 token 的理论字节数为 2 × 层数 × KV 头数 × 头维 × 元素字节数。1.5B 实验模型固定 revision `989aa7980e4cf806f80c7fef2b1adb7bc71aa306`，FP32 关闭 TF32，理论每 token 57344 字节。以同一序列回放 32 个解码位置，比较缓存与重算，长度 128/512 各 3 轮，共 12 条。最大绝对误差 ≤0.001、top-1 全一致。实际显存另受权重、工作区和内存池影响。
- RadixAttention 将共享 token 前缀关联到已计算的 KV 页。7B BF16 引擎逐组清缓存，再测开关、共享或不同前缀各 3 轮，每轮 8 条，共 96 条。保存 token IDs、哈希、冷/热状态与引擎 cached_tokens。关缓存应为 0，开启后共享热请求应 ≥512，其他 <512，同时检查输出 OK。
- FlashAttention 将注意力分块并维护在线 softmax 统计，减少中间矩阵的显存读写。PyTorch 强制选择 math/flash 各自后端，合成 BF16、B=1、H=8、dh=64、causal、dropout=0，长度 128/512/1024。预热 5 次，3 组各 10 次，共 18 条。最大绝对误差 ≤0.02，保留 profiler 算子和压缩 trace。最终服务使用 FlashInfer，单独核对实际运行后端。

## 仍需实测

Daytona 版本、缓存命中、首次启动及切换耗时、GPU 进程峰值与整卡显存、实际 KV 预算、鉴权记账开销、代理与直连 SSE 时间线、过载和取消恢复、两租户真实计费及工具任务、完整吞吐尾延迟与可持续并发、三项实验和控制端正式结果均待确认。若吞吐低，先按错误类别、排队时间和前缀命中分析，再单独改变并发或 KV 预算，固定输入复测。CPU 证据见 [测试记录](../results/README.md)。

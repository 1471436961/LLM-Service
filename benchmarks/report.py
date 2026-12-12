"""Generate charts and group-level percentiles from the public benchmark's raw rows."""
import json
from pathlib import Path
from statistics import median
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt


def main(out):
    groups = []
    for profile in ("baseline", "optimized"):
        records = [json.loads(line) for line in (out / f"{profile}-serving-raw.jsonl").read_text().splitlines()]
        summaries = json.loads((out / f"{profile}-serving-summary.json").read_text())
        if len(records) != 384 or len(summaries) != 8:
            raise ValueError("Incomplete V5 profile")
        for group in summaries:
            rows = [r for r in records if (r["workload"], r["concurrency"]) ==
                    (group["workload"], group["concurrency"])]
            if any(sum(r["repeat"] == rep for r in rows) != 16 for rep in range(3)):
                raise ValueError("Incomplete measurement cell")
            for metric in ("ttft", "tpot", "e2e"):
                values = [r[metric + "_ms"] for r in rows if r["ok"] and r["quality_pass"]
                          and r.get(metric + "_ms") is not None]
                group[metric + "_p50_ms"] = median(values) if values else None
            groups.append(group)
    (out / "comparison.json").write_text(json.dumps(groups, indent=2, allow_nan=False) + "\n")
    fig, axes = plt.subplots(2, 2, figsize=(11, 7), layout="constrained")
    for axis, (field, label) in zip(axes.flat, [
        ("output_tokens_per_second", "Correct output (tokens/s)"), ("ttft_p95_ms", "TTFT p95 (ms)"),
        ("tpot_p95_ms", "TPOT p95 (ms/token)"), ("e2e_p95_ms", "E2E p95 (ms)"),
    ]):
        for profile in ("baseline", "optimized"):
            for workload in ("short", "long"):
                cells = sorted([g for g in groups if g["profile"] == profile and g["workload"] == workload],
                               key=lambda g: g["concurrency"])
                axis.plot([g["concurrency"] for g in cells], [g[field] for g in cells], marker="o",
                          label=f"{profile} / {workload}")
        axis.set(title=label, xticks=[1, 4, 8, 16], xlabel="Concurrency")
        axis.grid(alpha=.25)
    axes[0, 0].legend(fontsize=8)
    fig.savefig(out / "comparison.png", dpi=150)


if __name__ == "__main__":
    main(Path(sys.argv[1]))

"""Generate charts and group-level percentiles from the public benchmark's raw rows."""
import json
from math import isfinite
from pathlib import Path
from statistics import median
import sys

def compare(group, config):
    """Compare complete cells only, without assigning points to practice data."""
    confirmation = config.get("calibration", {}).get("independent_confirmation", {})
    if config.get("status") != "calibrated" or confirmation.get("passed") is not True:
        return None
    target = next((row for row in config.get("targets") or []
                   if (row["workload"], row["concurrency"]) == (group["workload"], group["concurrency"])), None)
    if not target or group["requests"] != 48:
        return None
    checks = {}
    for field, bound in (("output_tokens_per_second", "min"), ("quality_goodput", "min"),
                         ("success_rate", "min"), ("quality_rate", "min"), ("slo_attainment", "min"),
                         ("ttft_p95_ms", "max"), ("tpot_p95_ms", "max"), ("e2e_p95_ms", "max")):
        limit = target.get(field + "_" + bound)
        value = group.get(field)
        if type(limit) not in (int, float) or not isfinite(limit):
            return None
        available = type(value) in (int, float) and isfinite(value)
        meets = available and (value >= limit if bound == "min" else value <= limit)
        checks[field] = {"actual": value, bound: limit, "meets": meets}
    return {"metrics": checks, "all_met": group.get("timing_complete") is True and
            all(check["meets"] for check in checks.values()), "official_score": False}


def main(out):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    config = json.loads((out / "acceptance.json").read_text())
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
            group["practice_comparison"] = compare(group, config)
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

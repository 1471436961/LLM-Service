"""Reconcile V5 practice files with the public client on PYTHONPATH. No inference."""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

from fetch_tools import PIN
from serving_benchmark import output_valid, summarize


def require(value, message):
    if not value:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_bytes())


def rows(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def audit(out):
    spec = out / "acceptance.json"
    require(sha256(spec.read_bytes()).hexdigest() == PIN, "V5 acceptance digest changed")
    config = read(spec)
    targets = {(t["workload"], t["concurrency"]): t for t in config["targets"]}
    groups = {(w["id"], c) for w in config["workloads"] for c in config["concurrencies"]}
    seed = None
    failures = []
    for profile in ("baseline", "optimized"):
        manifest = read(out / f"{profile}-benchmark-manifest.json")
        require(manifest["config_sha256"] == PIN and manifest["acceptance"] == config, profile)
        if seed is None:
            seed = manifest["seed"]
        require(type(seed) is int and seed == manifest["seed"], "unmatched seeds")
        raw = rows(out / f"{profile}-serving-raw.jsonl")
        warm = rows(out / f"{profile}-serving-warmup.jsonl")
        require(len(raw) == 384 and len(warm) == 48, "incomplete measurement or warmup")
        require(len({r["id"] for r in raw + warm}) == 432, "duplicate request")
        summaries = read(out / f"{profile}-serving-summary.json")
        require(Counter((g["workload"], g["concurrency"]) for g in summaries) == Counter(groups),
                "expected one summary per workload and concurrency")
        for group in summaries:
            key = workload, concurrency = group["workload"], group["concurrency"]
            cell = [r for r in raw if (r["workload"], r["concurrency"]) == key]
            require(len(cell) == 48 and group["profile"] == profile, str(key))
            for repeat in range(3):
                stem = f"{workload}-c{concurrency}-r{repeat}"
                inputs = read(out / f"{profile}-{stem}-inputs.json")
                require(inputs == read(out / f"baseline-{stem}-inputs.json"), f"inputs differ in {stem}")
                expected = {i["id"]: i["expected"] for i in inputs}
                selected = [r for r in cell if r["repeat"] == repeat]
                require(len(expected) == 16 and Counter(r["workload_id"] for r in selected) == Counter(expected.keys()),
                        f"missing or repeated workload in {stem}")
                for r in selected:
                    require(r["profile"] == profile and r["id"] == f"{profile}-{stem}-{r['workload_id']}",
                            f"invalid id in {stem}")
                    correct = r["ok"] and output_valid(r["text"], expected[r["workload_id"]])
                    require(correct == r["quality_pass"], f"quality mismatch {r['id']}")
                    if not correct:
                        failures.append((r["id"], r["error"] or "wrong_answer"))
            computed = summarize(cell, group["window_seconds"], targets.get(key))
            for field, value in computed.items():
                require(group[field] == value, f"{profile} {key} {field} does not match raw rows")
        print(profile, len(raw), "measured,", len(warm), "warmup, 8 summaries reconciled")
    print("Matched seed", seed, "and 24 pairs of input files")
    print("Failures retained", dict(Counter(reason for _, reason in failures)))
    return failures


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    audit(parser.parse_args().directory)

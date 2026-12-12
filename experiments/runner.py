import argparse
from datetime import datetime, UTC
import hashlib
from importlib import import_module, metadata
import json
import os
from pathlib import Path
import subprocess
import sys
from time import perf_counter

from server.config import MODEL_ID, MODEL_REVISION


class Evidence:
    def __init__(self, path, case):
        if any(parent.is_symlink() for parent in (path, *path.parents)):
            raise ValueError("Use a new, non-symlink evidence directory")
        path.mkdir(parents=True, exist_ok=True)
        if any(path.iterdir()):
            raise ValueError("Evidence directory must be empty")
        self.out = path
        self.manifest = {"case": case, "time": datetime.now(UTC).isoformat(), "complete": False,
                         "model": None, "revision": None, "parameters": {}, "software": {},
                         "gpu": None, "cuda": None, "commit": None}
        self.rows = []

    def save(self, name, value):
        data = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
        if len(data) > 256000:
            raise ValueError("Evidence file too large")
        (self.out / name).write_bytes(data + b"\n")

    def row(self, **values):
        with (self.out / "raw.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(values, allow_nan=False) + "\n")
        self.rows.append(values)


def tensor_hash(tensor):
    import torch
    return hashlib.sha256(tensor.detach().contiguous().view(torch.uint8).cpu().numpy().tobytes()).hexdigest()


def timed(call):
    import torch
    torch.cuda.synchronize()
    torch.cuda.reset_peak_memory_stats()
    begin = perf_counter()
    value = call()
    torch.cuda.synchronize()
    return value, dict(elapsed_ms=(perf_counter()-begin)*1000,
                       peak_allocated_bytes=torch.cuda.max_memory_allocated(),
                       peak_reserved_bytes=torch.cuda.max_memory_reserved())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", required=True, choices=("kv", "attention", "prefix"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    evidence = Evidence(args.out, args.case)
    manifest = evidence.manifest
    try:
        manifest["commit"] = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        manifest["gpu"] = subprocess.check_output(["nvidia-smi", "--query-gpu=name,uuid,driver_version,memory.total",
                                                   "--format=csv,noheader"], text=True).rstrip("\r\n")
        import torch
        manifest.update(software={k: metadata.version(k) for k in ("torch", "transformers", "sglang")},
                        cuda=torch.version.cuda)
        if args.case == "kv":
            manifest.update(model="Qwen/Qwen2.5-1.5B-Instruct", revision="989aa7980e4cf806f80c7fef2b1adb7bc71aa306")
        elif args.case == "prefix":
            manifest.update(model=os.getenv("MODEL_ID", MODEL_ID), revision=os.getenv("MODEL_REVISION", MODEL_REVISION))
        else:
            manifest.update(model="synthetic", revision="synthetic")
        subprocess.run(["bash", "setup.sh", "--stop"], check=True, timeout=35)
        run = import_module("experiments." + args.case).run
        summary, valid = run(evidence)
        evidence.save("summary.json", summary)
        manifest["complete"] = len(evidence.rows) == {"kv": 12, "attention": 18, "prefix": 96}[args.case]
        return 0 if valid and manifest["complete"] else 1
    except Exception as exc:
        manifest["error"] = type(exc).__name__
        raise
    finally:
        evidence.save("manifest.json", manifest)


if __name__ == "__main__":
    sys.exit(main())

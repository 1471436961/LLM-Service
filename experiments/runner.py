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

KV_MODEL = "Qwen/Qwen2.5-1.5B-Instruct"
KV_REVISION = "989aa7980e4cf806f80c7fef2b1adb7bc71aa306"


def identity(case):
    if case == "kv":
        # KV uses its own model even in a shell configured for the 7B service.
        if os.getenv("KV_DTYPE", "float32") != "float32":
            raise ValueError("KV requires float32")
        return dict(model=KV_MODEL, revision=KV_REVISION, input_source="token_ids", weights_loaded=True)
    model = os.getenv("MODEL_ID", MODEL_ID)
    revision = os.getenv("MODEL_REVISION", MODEL_REVISION)
    if (model, revision) != (MODEL_ID, MODEL_REVISION):
        raise ValueError("Expected the pinned service model and revision")
    return dict(model=model, revision=revision, input_source="synthetic_qkv" if case == "attention" else "token_ids",
                weights_loaded=case != "attention")


def sample_keys(case):
    if case == "prefix":
        return {(v, g, r, i) for v in ("off", "on") for g in ("shared", "unique")
                for r in range(3) for i in range(8)}
    variants, lengths = (("cache_off", "cache_on"), (128, 512)) if case == "kv" else (
        ("math", "flash"), (128, 512, 1024))
    return {(v, n, r) for v in variants for n in lengths for r in range(3)}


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
        self.remaining = sample_keys(case)

    def save(self, name, value):
        data = json.dumps(value, ensure_ascii=False, allow_nan=False).encode() + b"\n"
        if len(data) > 256000:
            raise ValueError("Evidence file too large")
        (self.out / name).write_bytes(data)

    def row(self, **values):
        fields = (("variant", "group", "repeat", "index") if self.manifest["case"] == "prefix"
                  else ("variant", "length", "repeat"))
        key = tuple(values[field] for field in fields)
        if key not in self.remaining:
            raise ValueError(f"Duplicate or unexpected sample: {key}")
        data = json.dumps(values, allow_nan=False).encode() + b"\n"
        with (self.out / "raw.jsonl").open("ab") as f:
            if f.tell() + len(data) > 256000:
                raise ValueError("Evidence file too large")
            f.write(data)
        self.remaining.remove(key)

    def finish(self, summary, valid):
        self.save("summary.json", summary)
        self.manifest["complete"] = not self.remaining
        self.manifest["correctness_pass"] = bool(valid and not self.remaining)
        if self.manifest["correctness_pass"]:
            return 0
        self.save("failure.json", dict(ok=False, error="missing_samples" if self.remaining else "check_failed",
                                       missing_samples=sorted(self.remaining)))
        return 1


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
        context = identity(args.case)
        manifest.update(model=context["model"], revision=context["revision"], input_source=context["input_source"],
                        weights_loaded=None if context["weights_loaded"] else False)
        subprocess.run(["bash", "setup.sh", "--stop"], check=True, timeout=35)
        run = import_module("experiments." + args.case).run
        summary, valid = run(evidence)
        manifest["weights_loaded"] = context["weights_loaded"]
        return evidence.finish(summary, valid)
    except Exception as exc:
        manifest["error"] = type(exc).__name__
        raise
    finally:
        evidence.save("manifest.json", manifest)


if __name__ == "__main__":
    sys.exit(main())

import gzip
import hashlib
import math

import torch
from torch.nn.attention import sdpa_kernel, SDPBackend
from torch.nn.functional import scaled_dot_product_attention
from torch.profiler import profile, ProfilerActivity
from experiments.runner import tensor_hash, timed


@torch.inference_mode()
def run(evidence):
    evidence.manifest["parameters"] = dict(lengths=[128, 512, 1024], warmup=5, groups=3, iterations=10,
                                           dtype="bfloat16", causal=True, dropout=0, B=1, H=8, dh=64,
                                           seed=20261018, atol=.02, rtol=.02, input_source="synthetic_qkv")
    torch.manual_seed(20261018)
    valid = True
    errors = {}
    for length in (128, 512, 1024):
        shape = (1, 8, length, 64)
        qkv = [torch.randn(shape, device="cuda", dtype=torch.bfloat16) for _ in range(3)]
        hashes = [tensor_hash(t) for t in qkv]
        runs, verified = {}, {}

        def compute(iterations):
            for _ in range(iterations):
                output = scaled_dot_product_attention(*qkv, is_causal=True, dropout_p=0.0)
            return output

        for name, backend in (("math", SDPBackend.MATH), ("flash", SDPBackend.FLASH_ATTENTION)):
            with sdpa_kernel(backend):
                compute(5)
                with profile(activities=[ProfilerActivity.CPU, ProfilerActivity.CUDA]) as prof:
                    compute(1)
                    torch.cuda.synchronize()
                ops = sorted({op.key for op in prof.key_averages()})
                evidence.save(f"{name}-{length}-operators.json", ops)
                trace = evidence.out / f"{name}-{length}.trace.json.gz"
                prof.export_chrome_trace(str(trace))
                checksum = hashlib.sha256(gzip.decompress(trace.read_bytes())).hexdigest()
                evidence.save(f"{name}-{length}-trace-sha256.json",
                              {"file": trace.name, "sha256": checksum, "scope": "uncompressed_json"})
                expected = "attention_math" if name == "math" else "flash_attention"
                verified[name] = any(expected in op and "for_cpu" not in op for op in ops)
                valid &= verified[name]
                runs[name] = []
                for _ in range(3):
                    result, stats = timed(lambda: compute(10))
                    # Retained outputs must not inflate the next run's CUDA peak.
                    runs[name].append((result.cpu(), stats))
                    del result
        for repeat in range(3):
            baseline, flash = (runs[name][repeat][0] for name in ("math", "flash"))
            error = (baseline.float()-flash.float()).abs().max().item()
            if not math.isfinite(error):
                error = None
            errors[f"{length}-{repeat}"] = error
            valid &= error is not None and error <= .02
            for name in ("math", "flash"):
                output, stats = runs[name][repeat]
                stats["elapsed_ms"] /= 10
                problem = ("backend_unverified" if not verified[name] else "nonfinite_output" if error is None else
                           "attention_tolerance_exceeded" if error > .02 else None)
                evidence.row(variant=name, length=length, repeat=repeat, shape=shape, output_shape=list(output.shape),
                             input_hashes=hashes, max_abs_error=error, atol=.02, rtol=.02,
                             ok=problem is None, error=problem, **stats)
    return {"max_abs_errors": errors, "elapsed_ms_unit": "per invocation"}, valid

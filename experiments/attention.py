import torch
from torch.nn.attention import sdpa_kernel, SDPBackend
from torch.nn.functional import scaled_dot_product_attention
from torch.profiler import profile, ProfilerActivity
from experiments.runner import tensor_hash, timed


@torch.inference_mode()
def run(evidence):
    evidence.manifest["parameters"] = dict(lengths=[128, 512, 1024], warmup=5, groups=3, iterations=10,
                                           dtype="bfloat16", causal=True, dropout=0)
    torch.manual_seed(20261018)
    valid = True
    errors = {}
    for length in (128, 512, 1024):
        shape = (1, 8, length, 64)
        qkv = [torch.randn(shape, device="cuda", dtype=torch.bfloat16) for _ in range(3)]
        hashes = [tensor_hash(t) for t in qkv]
        runs = {}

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
                trace = evidence.out / f"{name}-{length}-trace.json.gz"
                prof.export_chrome_trace(str(trace))
                valid &= any(("attention_" + name) in op or (name == "flash" and "flash_attention" in op) for op in ops)
                runs[name] = [timed(lambda: compute(10)) for _ in range(3)]
        for repeat in range(3):
            math, flash = (runs[name][repeat][0] for name in ("math", "flash"))
            error = (math.float()-flash.float()).abs().max().item()
            errors[f"{length}-{repeat}"] = error
            valid &= error <= .02
            for name in ("math", "flash"):
                output, stats = runs[name][repeat]
                stats["elapsed_ms"] /= 10
                evidence.row(variant=name, length=length, repeat=repeat, shape=shape, output_shape=list(output.shape),
                             input_hashes=hashes, max_abs_error=error, atol=.02, rtol=.02, **stats)
    return {"max_abs_errors": errors, "elapsed_ms_unit": "per invocation"}, valid

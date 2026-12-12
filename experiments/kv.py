import torch
from transformers import AutoModelForCausalLM
from experiments.runner import timed, tensor_hash


@torch.inference_mode()
def run(evidence):
    meta = evidence.manifest
    meta["parameters"] = dict(lengths=[128, 512], decode_tokens=32, warmup=1, repeats=3, dtype="float32")
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.backends.cudnn.allow_tf32 = False
    torch.manual_seed(20261018)
    model = AutoModelForCausalLM.from_pretrained(meta["model"], revision=meta["revision"], dtype=torch.float32,
                                                 attn_implementation="eager").eval().cuda()
    cfg = model.config
    layers, heads = cfg.num_hidden_layers, cfg.num_key_value_heads
    dim = cfg.hidden_size // cfg.num_attention_heads
    budget = 2 * layers * heads * dim * 4
    summary = dict(layers=layers, KV_heads=heads, head_dim=dim, dtype_bytes=4, KV_bytes_per_token=budget,
                   measurements=[])
    valid = True
    for length in (128, 512):
        prompt = torch.randint(100, 20000, (1, length), device="cuda")
        continuation = torch.randint(100, 20000, (1, 32), device="cuda")
        summary["measurements"].append(dict(length=length, KV_bytes_one_request=(length+32)*budget,
                                            KV_bytes_eight_requests=8*(length+32)*budget))

        def replay(use_cache):
            tokens = prompt
            past = None
            logits = []
            for pos in range(32):
                result = model(input_ids=tokens, past_key_values=past, use_cache=use_cache, logits_to_keep=1)
                logits.append(result.logits[:, -1].clone())
                past = result.past_key_values if use_cache else None
                step = continuation[:, pos:pos+1]
                tokens = step if use_cache else torch.cat((tokens, step), dim=1)
            return torch.cat(logits, dim=0)

        for use_cache in (False, True):
            replay(use_cache)
        for repeat in range(3):
            off, off_stats = timed(lambda: replay(False))
            on, on_stats = timed(lambda: replay(True))
            delta = (on-off).abs().max().item()
            agree = (on.argmax(-1) == off.argmax(-1)).float().mean().item()
            valid &= delta <= .001 and agree == 1
            for variant, stats in (("cache_off", off_stats), ("cache_on", on_stats)):
                evidence.row(variant=variant, length=length, repeat=repeat, input_hash=tensor_hash(prompt),
                             continuation_hash=tensor_hash(continuation), decode_tokens=32, dtype="float32",
                             max_abs_error=delta, atol=.001, rtol=1e-5, top1_agreement=agree, **stats)
            del on, off
    return summary, valid

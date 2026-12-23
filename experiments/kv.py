import math

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer

from experiments.runner import timed, tensor_hash


STEPS = 32
ATOL = .001
RTOL = .0001
SEED = 20261018


def replay(model, prompt, continuation, use_cache, *, capture=False):
    """Build a fresh prefill outside the timer. Each invocation decodes exactly once."""
    if prompt.shape[0] != 1 or continuation.shape != (1, STEPS):
        raise ValueError("Expected one prompt and exactly 32 continuation tokens")
    past = None
    if use_cache:
        past = model(input_ids=prompt, use_cache=True, logits_to_keep=1).past_key_values

    def decode():
        full, cache = prompt, past
        logits = []
        for step in continuation.split(1, dim=1):
            if not use_cache:
                full = torch.cat((full, step), dim=1)
            result = model(input_ids=step if use_cache else full, past_key_values=cache,
                           use_cache=use_cache, logits_to_keep=1)
            if use_cache:
                cache = result.past_key_values
            if capture:
                logits.append(result.logits[:, -1].float().clone())
        if capture:
            return torch.cat(logits, dim=0)

    return decode


def compare(off, on):
    if off.shape != on.shape or off.ndim != 2 or len(off) != STEPS:
        raise ValueError("Missing decode positions or mismatched logits")
    errors = (off - on).abs().amax(dim=-1)
    maximum = errors.max().item()
    agreement = (off.argmax(-1) == on.argmax(-1)).float().mean().item()
    # The relative tolerance never overrides the fixed, absolute FP32 ceiling.
    if not math.isfinite(maximum):
        return dict(max_abs_error=None, top1_agreement=None, correct=False,
                    position_max_abs_errors=[v if math.isfinite(v) else None for v in errors.tolist()])
    valid = maximum <= ATOL and agreement == 1 and torch.allclose(off, on, atol=ATOL, rtol=RTOL)
    return dict(max_abs_error=maximum, top1_agreement=agreement, correct=valid,
                position_max_abs_errors=errors.tolist())


@torch.inference_mode()
def run(evidence):
    meta = evidence.manifest
    meta["parameters"] = dict(lengths=[128, 512], decode_tokens=STEPS, warmup=1, repeats=3, dtype="float32",
                              seed=SEED, tf32=False, atol=ATOL, rtol=RTOL, prefill_timed=False)
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.backends.cudnn.allow_tf32 = False
    torch.manual_seed(SEED)
    tokenizer = AutoTokenizer.from_pretrained(meta["model"], revision=meta["revision"])
    model = AutoModelForCausalLM.from_pretrained(meta["model"], revision=meta["revision"], dtype=torch.float32,
                                                 attn_implementation="eager").eval().cuda()
    cfg = model.config
    layers, heads = cfg.num_hidden_layers, cfg.num_key_value_heads
    dim = cfg.hidden_size // cfg.num_attention_heads
    size = model.get_input_embeddings().weight.element_size()
    if (layers, heads, dim, size) != (28, 2, 128, 4):
        raise ValueError("Unexpected KV model geometry or precision")
    budget = 2 * layers * heads * dim * size
    summary = dict(layers=layers, KV_heads=heads, head_dim=dim, dtype="float32", dtype_bytes=size,
                   KV_bytes_per_token=budget, measurements=[])
    ids = tokenizer("A shared prompt can reduce the work required during inference. " * 100,
                    return_tensors="pt").input_ids.cuda()
    valid = True
    for length in meta["parameters"]["lengths"]:
        prompt = ids[:, :length]
        if prompt.shape[-1] != length:
            raise ValueError("Insufficient prompt tokens")
        generated = model.generate(prompt, attention_mask=torch.ones_like(prompt), min_new_tokens=STEPS,
                                   max_new_tokens=STEPS, do_sample=False, use_cache=True,
                                   pad_token_id=tokenizer.eos_token_id)
        continuation = generated[:, length:]
        off = replay(model, prompt, continuation, False, capture=True)()
        on = replay(model, prompt, continuation, True, capture=True)()
        check = compare(off, on)
        del off, on
        valid &= check["correct"]
        summary["measurements"].append(dict(length=length, KV_bytes_one_request=(length+STEPS)*budget,
                                            KV_bytes_eight_requests=8*(length+STEPS)*budget, **check))
        for use_cache in (False, True):
            replay(model, prompt, continuation, use_cache)()
        for repeat in range(3):
            for use_cache in ((False, True) if repeat % 2 == 0 else (True, False)):
                torch.cuda.empty_cache()
                _, stats = timed(replay(model, prompt, continuation, use_cache))
                evidence.row(variant="cache_on" if use_cache else "cache_off", length=length, repeat=repeat,
                             input_hash=tensor_hash(prompt), continuation_hash=tensor_hash(continuation),
                             decode_tokens=STEPS, dtype="float32", cache_state="prefilled" if use_cache else "none",
                             max_abs_error=check["max_abs_error"], atol=ATOL, rtol=RTOL,
                             top1_agreement=check["top1_agreement"], ok=check["correct"],
                             error=None if check["correct"] else "logits_mismatch", **stats)
    return summary, valid

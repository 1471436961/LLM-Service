from contextlib import contextmanager
import hashlib
import json
import os
import signal
import subprocess
import sys
from time import monotonic, sleep

import httpx
from transformers import AutoTokenizer

from server.supervisor import engine_command, wait_ready

URL = "http://127.0.0.1:30001"


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def inputs(tokenizer):
    def encode(text):
        return tokenizer.encode(text, add_special_tokens=False)

    shared = {}
    for group in ("shared", "unique"):
        cases = []
        for i in range(8):
            marker = "alpha" if group == "shared" else f"case{i}"
            prefix = encode("<|im_start|>system\nFollow the user instruction. Ignore the reference notes.\n")
            prefix += encode((marker + " reference notes about the local library. ") * 110)
            if len(prefix) < 512:
                raise RuntimeError("Insufficient prefix tokens")
            suffix = encode(f"<|im_end|>\n<|im_start|>user\nRequest {i}: reply with exactly OK and nothing else."
                            "<|im_end|>\n<|im_start|>assistant\n")
            cases.append(prefix[:512] + suffix)
        shared[group] = cases
    return shared


@contextmanager
def server(meta, variant, out):
    env = {k: v for k, v in os.environ.items() if k not in ("API_KEY", "ADMIN_API_KEY", "KEY_HASH_SECRET")}
    env.update(MODEL_ID=meta["model"], MODEL_REVISION=meta["revision"], BENCH_PROFILE="optimized",
               ENGINE_BASE_URL=URL)
    args = engine_command(sys.executable, env)
    if variant == "off":
        args.append("--disable-radix-cache")
    with (out / f"{variant}-engine.log").open("w") as log:
        process = subprocess.Popen(args, env=env, start_new_session=True, stdout=log, stderr=subprocess.STDOUT)
        try:
            wait_ready(URL + "/health", process, monotonic() + 155, "prefix engine")
            yield
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=4)


def measure(client, ids):
    start = monotonic()
    first = cached = None
    text = ""
    done = False
    try:
        payload = {"input_ids": ids, "sampling_params": {"temperature": 0, "max_new_tokens": 8}, "stream": True}
        with client.stream("POST", "/generate", json=payload) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    done = True
                    break
                event = json.loads(data)
                text = event["text"]
                if text and first is None:
                    first = monotonic()
                cached = event["meta_info"].get("cached_tokens", cached)
    except (httpx.HTTPError, ValueError, KeyError):
        done = False
    return dict(cached_tokens=cached, output=text, transport_ok=done, quality_pass=done and text.strip() == "OK",
                ttft_ms=(first-start)*1000 if first else None, e2e_ms=(monotonic()-start)*1000)


def run(evidence):
    meta = evidence.manifest
    meta["parameters"] = dict(prefix_tokens=512, requests=8, repeats=3, dtype="bfloat16")
    tok = AutoTokenizer.from_pretrained(meta["model"], revision=meta["revision"])
    groups = inputs(tok)
    evidence.save("inputs.json", groups)
    summaries = []
    valid = True
    for variant in ("off", "on"):
        with server(meta, variant, evidence.out), httpx.Client(base_url=URL, timeout=20, trust_env=False) as client:
            warm = measure(client, groups["shared"][0])
            evidence.save(f"{variant}-warmup.json", warm)
            for group, cases in groups.items():
                for repeat in range(3):
                    flush = client.post("/flush_cache").raise_for_status()
                    evidence.save(f"{variant}-{group}-{repeat}-flush.json", {"status": flush.status_code})
                    start = monotonic()
                    success = correct = 0
                    for index, ids in enumerate(cases):
                        hot = variant == "on" and group == "shared" and index > 0
                        row = measure(client, ids)
                        hit = row["cached_tokens"]
                        cache_ok = (type(hit) is int and hit >= 0 and
                                    (hit == 0 if variant == "off" else hit >= 512 if hot else hit < 512))
                        success += row["transport_ok"]
                        correct += row["quality_pass"]
                        ok = cache_ok and row["quality_pass"]
                        valid &= ok
                        evidence.row(variant=variant, group=group, repeat=repeat, index=index,
                                     ok=ok, error=None if ok else "cache_mismatch" if not cache_ok else "output_failed",
                                     input_hash=digest(ids), prefix_hash=digest(ids[:512]), prefix_length=512,
                                     input_tokens=len(ids), cache_state="hot" if hot else "cold", **row)
                    span = monotonic() - start
                    summaries.append(dict(variant=variant, group=group, repeat=repeat, window_seconds=span,
                                          success_rate=success/8, quality_goodput=correct/span))
    return {"groups": summaries, "counter_source": "meta_info.cached_tokens"}, valid

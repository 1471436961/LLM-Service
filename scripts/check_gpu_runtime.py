"""Exercise an otherwise idle local optimized service. Never send the API key to SGLang."""
import argparse
import asyncio
from collections import Counter
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import subprocess
from time import monotonic

import httpx

CHAT = "/v1/chat/completions"
PROMPT = "Write all the numbers from one to one thousand in English words, in order."


async def stream(client, body, *, cancel=False):
    start = monotonic()
    times = []
    done = False
    async with client.stream("POST", CHAT, json=body) as response:
        response.raise_for_status()
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                done = True
                break
            item = json.loads(payload)
            if item.get("choices") and item["choices"][0]["delta"].get("content"):
                times.append(round((monotonic() - start)*1000, 3))
                if cancel and len(times) == 3:
                    break
    return dict(content_events_ms=times, done=done, elapsed_ms=round((monotonic()-start)*1000, 3))


async def snapshot(api, engine):
    metrics = (await api.get("/metrics")).raise_for_status().json()
    loads = (await engine.get("/v1/loads")).raise_for_status().json()["loads"][0]
    usage = (await api.get("/v1/usage")).raise_for_status().json()["summary"]
    return dict(gateway=metrics, engine=loads, reserved_micro_usd=usage["reserved_micro_usd"])


async def drained(api, engine):
    start = monotonic()
    while True:
        state = await snapshot(api, engine)
        g = state["gateway"]
        # Missing final usage stays reserved for reconciliation, independently of GPU work.
        idle = not (g["active"] or g["queued"] or state["engine"]["num_total_reqs"])
        if idle or monotonic()-start > 12:
            return dict(**state, idle=idle, wait_ms=round((monotonic()-start)*1000, 3))
        await asyncio.sleep(.2)


async def agent(api, index):
    order = f"A{20417+index}"
    facts = {"status": "shipped", "eta_days": 3+index}
    result = await api.post("/agent/run", json={
        "task": f"Where is order {order}? Return order_id, status and eta_days.",
        "tool_data": {"orders": {order: facts}}})
    return dict(status=result.status_code, correct=result.json().get("answer") == {"order_id": order, **facts},
                calls=result.json().get("usage", {}).get("model_calls"))


async def run(report, api, engine):
    info = (await api.get("/info")).raise_for_status().json()
    if info["profile"] != "optimized" or info["engine"] != "sglang":
        raise RuntimeError("Expected the optimized SGLang gateway")
    request = dict(model=info["model_id"], messages=[{"role": "user", "content": PROMPT}],
                   stream=True, temperature=0, max_tokens=48, stream_options={"include_usage": True})
    report["before"] = await drained(api, engine)
    if not report["before"]["idle"]:
        raise RuntimeError("Service must be idle before this test")
    pairs = report["timeline"] = []
    for i in range(4):
        for name in (("engine", "gateway") if i % 2 == 0 else ("gateway", "engine")):
            result = await stream(engine if name == "engine" else api, request)
            pairs.append(dict(pair=i, route=name, **result))

    long = dict(request, max_tokens=1536)
    cancelled, *agents = await asyncio.gather(
        stream(api, long, cancel=True), *(agent(api, i) for i in range(3)))
    report.update(disconnect=cancelled, agents=agents)
    after = report["after_disconnect"] = await drained(api, engine)
    prior = report["before"]["gateway"]["counters"]
    counts = after["gateway"]["counters"]
    config = info["config"]
    # Keep long calls in flight only until the first backpressure response.
    total = config["gateway_slots"] + config["gateway_queue"] + 4
    async def submit():
        r = await api.post(CHAT, json={**long, "stream": False, "stream_options": None})
        return r.status_code, r.json().get("error", {}).get("code"), r.headers.get("retry-after")

    tasks = [asyncio.create_task(submit()) for _ in range(total)]
    try:
        await asyncio.wait(tasks, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        report["during_burst"] = await snapshot(api, engine)
    finally:
        for task in tasks:
            task.cancel()
    responses = await asyncio.gather(*tasks, return_exceptions=True)
    report["burst"] = dict(requests=total, outcomes=dict(Counter(
        type(r).__name__ if isinstance(r, BaseException) else str(r) for r in responses)))
    drained_state = report["after_burst"] = await drained(api, engine)
    recovery = report["recovery"] = await stream(api, request)
    report["final"] = await drained(api, engine)
    report["checks"] = dict(
        progressive=all(r["done"] and len(r["content_events_ms"]) > 1 for r in pairs),
        agents=all(a["status"] == 200 and a["correct"] and a["calls"] == 2 for a in report["agents"]),
        disconnect=after["idle"] and not report["disconnect"]["done"] and
            len(report["disconnect"]["content_events_ms"]) == 3 and
            all(counts[k] > prior[k] for k in ("cancelled", "abort_acknowledged")),
        backpressure=any(isinstance(r, tuple) and r[:2] == (429, "queue_full") and r[2] for r in responses),
        released=drained_state["idle"] and report["final"]["idle"],
        recovered=recovery["done"] and len(recovery["content_events_ms"]) > 1)


async def main(out):
    report = {"started_at": datetime.now(UTC).isoformat(), "official_score": False,
              "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()}
    port = int(os.getenv("PORT", "8000"))
    headers = {"Authorization": "Bearer " + os.environ["API_KEY"]}
    with out.open("x", encoding="utf8") as evidence:
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", headers=headers, trust_env=False,
                                         limits=httpx.Limits(max_connections=132), timeout=45) as api, \
                       httpx.AsyncClient(base_url="http://127.0.0.1:30001", trust_env=False, timeout=45) as engine:
                await run(report, api, engine)
        except Exception as exc:
            report["error"] = type(exc).__name__
            raise
        finally:
            report["finished_at"] = datetime.now(UTC).isoformat()
            json.dump(report, evidence, indent=2, allow_nan=False)
            evidence.write("\n")
    print(report["checks"])
    return 0 if all(report["checks"].values()) else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, type=Path)
    raise SystemExit(asyncio.run(main(parser.parse_args().out)))

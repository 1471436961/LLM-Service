"""Linux integration test. Run from an isolated project copy with no active service."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
from time import monotonic, sleep

import httpx


ROOT = Path(__file__).resolve().parents[1]
MODEL = "Qwen/Qwen2.5-7B-Instruct"
API = "http://127.0.0.1:18200"
ENGINE = "http://127.0.0.1:18201"
CHAT = {"model": MODEL, "messages": [{"role": "user", "content": "test"}], "max_tokens": 50}


def wait_for(predicate, seconds=10):
    start = monotonic()
    while monotonic() - start < seconds:
        try:
            if predicate():
                return
        except httpx.TransportError:
            pass
        sleep(.05)
    raise AssertionError("Condition timed out")


def test(data, env, client, fixture, report):
    def setup():
        begin = monotonic()
        subprocess.run(["bash", "setup.sh", "--contract-test"], cwd=ROOT, check=True, env=env, timeout=590)
        pid = int((data / "gateway.pid").read_text())
        sockets = {os.readlink(entry) for entry in Path(f"/proc/{pid}/fd").iterdir()}
        with Path("/proc/net/tcp").open() as tcp:
            assert any(line.split()[1].endswith(f":{18200:04X}") and line.split()[3] == "0A" and
                       "socket:[" + line.split()[9] + "]" in sockets for line in list(tcp)[1:])
        return pid, round(monotonic() - begin, 3)

    def configure(**overrides):
        fixture.post("/__fixture/configure", json={"delay": 0, "pause_after_usage": 0, "omit_usage": False,
                                                  **overrides}).raise_for_status()

    def state():
        return fixture.get("/__fixture/state").raise_for_status().json()

    def usage():
        return client.get("/v1/usage").raise_for_status().json()

    def metrics():
        return client.get("/metrics").raise_for_status().json()

    def first(response, *, after_usage=False):
        response.raise_for_status()
        lines = response.iter_lines()
        for line in lines:
            if line.startswith("data: {"):
                event = json.loads(line[6:])
                if event.get("usage") if after_usage else event.get("choices") and event["choices"][0]["delta"].get("content"):
                    # Retain the iterator. Closing it also closes the HTTP response.
                    return response.headers["x-request-id"], lines
        raise AssertionError("missing stream event")

    pid, report["first_setup_s"] = setup()
    again, report["repeat_setup_s"] = setup()
    assert pid == again
    report["same_listener_pid"] = True
    configure()
    result = subprocess.run([sys.executable, "scripts/check_control_plane.py", "--base-url", API,
                             "--suite", "mock", "--out", "results/control-plane-mock.json"], env=env, cwd=ROOT)
    report["http_checks_exit"] = result.returncode
    admin = {"Authorization": "Bearer " + env["ADMIN_API_KEY"]}
    tenant = client.post("/admin/tenants", headers=admin, json={"name": "Gate", "rpm_limit": 60,
                         "token_limit": 100000, "balance_micro_usd": 500, "concurrency_limit": 1}).raise_for_status().json()
    tid = tenant["tenant_id"]
    def issue():
        raw = client.post(f"/admin/tenants/{tid}/keys", headers=admin, json={"name": "probe"}).raise_for_status().json()["api_key"]
        for file in (*data.iterdir(), *(ROOT / ".runtime").glob("*.log")):
            if file.is_file():
                assert raw.encode() not in file.read_bytes()
        return {"Authorization": "Bearer " + raw}

    key1, key2 = issue(), issue()
    report["issued_key_absent_from_data_and_logs"] = True
    configure(delay=60)
    before = len(state()["calls"])
    with client.stream("POST", "/v1/chat/completions", headers=key1, json={**CHAT, "stream": True}) as response:
        rid, lines = first(response)
        with ThreadPoolExecutor(19) as pool:
            codes = list(pool.map(lambda _: client.post("/v1/chat/completions", headers=key2, json=CHAT).status_code, range(19)))
        assert codes.count(402) == 19 and len(state()["calls"]) == before + 1
        client.post(f"/admin/tenants/{tid}/credits", headers={**admin, "Idempotency-Key": secrets.token_hex(8)},
                    json={"delta_micro_usd": 500, "reason": "test concurrent cap"}).raise_for_status()
        probe = client.post("/v1/chat/completions", headers=key2, json=CHAT)
        assert probe.status_code == 429, (probe.status_code, metrics(), client.get("/v1/usage", headers=key2).json()["summary"])
    wait_for(lambda: rid in state()["aborted"] and metrics()["active"] == metrics()["queued"] == 0)
    cancelled = client.get("/v1/usage", headers=key2).json()["items"][0]
    assert cancelled["status"] == "pending_reconciliation" and cancelled["cost_micro_usd"] is None
    report["reservation_and_cancel"] = {"admitted": 1, "quota_rejections": 19, "concurrency_rejected": True,
                                        "abort_same_rid": True, "status": cancelled["status"]}
    configure()
    client.post("/v1/chat/completions", headers=key2, json=CHAT).raise_for_status()
    assert metrics()["counters"]["abort_acknowledged"] > 0
    for known in (False, True):
        configure(**({"pause_after_usage": 12} if known else {"delay": 12}))
        before = usage()["summary"]
        with client.stream("POST", "/v1/chat/completions", json={
                **CHAT, "stream": True, "stream_options": {"include_usage": True}}) as response:
            rid, lines = first(response, after_usage=known)
            assert usage()["summary"]["reserved_micro_usd"] == 500
            os.kill(pid, signal.SIGKILL)
        begin = monotonic()
        pid, _ = setup()
        ledger = usage()
        row = next(r for r in ledger["items"] if r["request_id"] == rid)
        assert ledger["summary"]["reserved_micro_usd"] == ledger["summary"]["reserved_tokens"] == 0
        assert row["cost_micro_usd"] == (500 if known else None)
        assert before["balance_micro_usd"] - ledger["summary"]["balance_micro_usd"] == (500 if known else 0)
        if not known:
            audit = client.get("/admin/audit", headers=admin).json()
            assert any(r["action"] == "credit_adjustment" and r["resource_id"] == rid for r in audit["items"])
        elapsed = monotonic() - begin
        assert elapsed < 60
        report["recovery_usage" if known else "recovery_unknown"] = dict(
            seconds=round(elapsed, 3), cost_micro_usd=row["cost_micro_usd"], status=row["status"])
        assert setup()[0] == pid and usage()["summary"] == ledger["summary"]
    configure(omit_usage=True)
    truncated = client.post("/v1/chat/completions", json={**CHAT, "stream": True})
    assert "upstream_protocol" in truncated.text and "[DONE]" not in truncated.text
    report["missing_usage_rejected"] = True
    assert result.returncode == 0


def main():
    fixture_path = Path(sys.argv[1]).resolve()
    assert hashlib.sha256(fixture_path.read_bytes()).hexdigest() == "ef860b68237f946d2394f00e48eb2f8d3c17bded84861542232cefbeed66d19c"
    assert not (ROOT / ".runtime/services.json").exists(), "Use an isolated copy"
    report = {"official_score": False, "passed": False,
              "commit_sha": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()}
    (ROOT / "results").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as directory:
        env = dict(os.environ, DATA_DIR=directory, PORT="18200", HOST="127.0.0.1", ENGINE_BASE_URL=ENGINE,
                   MODEL_ID=MODEL, API_KEY=secrets.token_urlsafe(32), ADMIN_API_KEY=secrets.token_urlsafe(32),
                   KEY_HASH_SECRET=secrets.token_urlsafe(32))
        control = secrets.token_urlsafe(32)
        process = subprocess.Popen([sys.executable, str(fixture_path)], env=dict(os.environ, FIXTURE_CONTROL_KEY=control,
                                    FIXTURE_MODEL=MODEL, FIXTURE_PORT="18201"))
        try:
            with httpx.Client(base_url=API, headers={"Authorization": "Bearer " + env["API_KEY"]}, trust_env=False, timeout=25) as client, \
                 httpx.Client(base_url=ENGINE, headers={"Authorization": "Bearer " + control}, trust_env=False) as fixture:
                wait_for(lambda: fixture.get("/health").status_code == 200)
                assert process.poll() is None
                test(Path(directory), env, client, fixture, report)
                subprocess.run(["bash", "setup.sh", "--stop"], env=env, check=True)
                assert fixture.get("/health").status_code == 200
                report["fixture_survived_stop"] = True
                report["passed"] = True
        finally:
            subprocess.run(["bash", "setup.sh", "--stop"], env=env, timeout=25)
            process.terminate()
            process.wait(timeout=10)
            (ROOT / "results/linux-contract.json").write_text(json.dumps(report, indent=2) + "\n")
            print(report, flush=True)


if __name__ == "__main__":
    main()

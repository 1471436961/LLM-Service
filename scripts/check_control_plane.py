"""HTTP-only credential-service smoke and accounting checks on an owned service."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, UTC
import ipaddress
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from urllib.parse import urlsplit

import httpx


def utc():
    return datetime.now(UTC).isoformat()


def require(condition, label):
    if not condition:
        raise AssertionError(label)


class Checks:
    def __init__(self, client, env, suite):
        self.client = client
        self.admin = env["ADMIN_API_KEY"]
        self.key = env["API_KEY"]
        self.suite = suite
        self.rows = []
        self.created = []
        self.model = self.get("/info", self.key)["model_id"]
        info = self.get("/info", self.key)
        expected = "sglang" if suite == "live" else "controller-mock"
        require(info["engine"] == expected, "wrong_engine_for_suite")
        self.chat = {"model": self.model, "messages": [{"role": "user", "content": "Write a short greeting."}],
                     "temperature": 0, "max_tokens": 50, "stream": False}

    def request(self, method, route, key, body=None, expected=200, idem=None):
        headers = {"Authorization": "Bearer " + key}
        if idem:
            headers["Idempotency-Key"] = idem
        response = self.client.request(method, route, headers=headers, json=body)
        if expected is not None:
            require(response.status_code == expected, f"{method} {route.split('?')[0]} HTTP {response.status_code}")
        return response

    def get(self, path, key):
        return self.request("GET", path, key).json()

    def post(self, path, body, expected=200):
        return self.request("POST", path, self.admin, body, expected).json()

    def create(self, name, **limits):
        obj = {"name": name + "-" + secrets.token_hex(4), "balance_micro_usd": 100000,
               "token_limit": 100000, "rpm_limit": 200, "concurrency_limit": 32, **limits}
        tenant = self.post("/admin/tenants", obj, 201)["tenant_id"]
        self.created.append(tenant)
        return tenant

    def issue(self, tenant, **options):
        return self.post(f"/admin/tenants/{tenant}/keys", {"name": "verification", **options}, 201)

    def generate(self, key, *, stream=False, expected=200, idem=None, **updates):
        response = self.request("POST", "/v1/chat/completions", key,
                                {**self.chat, "stream": stream, **updates}, expected, idem)
        if expected == 200:
            require(bool(response.headers.get("X-Request-ID")), "missing_request_id")
            if stream:
                require(response.text.rstrip().endswith("data: [DONE]"), "missing_done")
                chunks = [json.loads(s[6:]) for s in response.text.splitlines() if s.startswith("data: {")]
                require(any(c.get("choices") and c["choices"][0]["delta"].get("content") for c in chunks), "no_content")
            else:
                require(bool(response.json()["choices"][0]["message"]["content"]), "no_content")
        return response

    def reconcile(self, tenant, credential, *, stream):
        """Check a single completed call against both views of the same ledger."""
        key = credential["api_key"]
        before = self.get("/v1/usage", key)["summary"]
        price = self.get("/admin/pricing", self.admin)
        require(price["items"][0]["pricing_version"] == price["pricing_version"], "current_price_version")
        options = {"stream_options": {"include_usage": True}} if stream else {}
        response = self.generate(key, stream=stream, **options)
        rid = response.headers["x-request-id"]
        if stream:
            events = [s[6:] for s in response.text.splitlines() if s.startswith("data: ")]
            require(events.count("[DONE]") == 1 and events[-1] == "[DONE]", "invalid_done")
            chunks = [json.loads(s) for s in events[:-1]]
            require(all("error" not in c for c in chunks), "stream_error")
            content = [i for i, c in enumerate(chunks) if c.get("choices") and c["choices"][0]["delta"].get("content")]
            stops = [i for i, c in enumerate(chunks) if c.get("choices") and c["choices"][0].get("finish_reason")]
            metered = [i for i, c in enumerate(chunks) if c.get("usage") is not None]
            require(content and len(stops) == len(metered) == 1 and content[-1] <= stops[0] <= metered[0],
                    "invalid_stream_order")
            usage = chunks[metered[0]]["usage"]
        else:
            usage = response.json()["usage"]
        inp, out = usage["prompt_tokens"], usage["completion_tokens"]
        require(all(type(n) is int and n > 0 for n in (inp, out)), "invalid_tokens")
        cost = inp * price["input_micro_usd_per_token"] + out * price["output_micro_usd_per_token"]
        ledger = self.get("/v1/usage", key)
        require(ledger == self.get("/admin/usage?tenant_id=" + tenant, self.admin), "admin_ledger_mismatch")
        rows = [r for r in ledger["items"] if r["request_id"] == rid]
        require(len(rows) == 1, "missing_or_duplicate_charge")
        expected = dict(tenant_id=tenant, key_id=credential["key_id"], route="/v1/chat/completions",
                        parent_request_id=None, model=self.model, status="completed", input_tokens=inp,
                        output_tokens=out, pricing_version=price["pricing_version"], cost_micro_usd=cost,
                        reserved_micro_usd=0)
        for field, value in expected.items():
            require(rows[0][field] == value, "ledger_mismatch_" + field)
        summary = ledger["summary"]
        for field, delta in dict(requests=1, input_tokens=inp, output_tokens=out, used_tokens=inp+out,
                                 cost_micro_usd=cost, balance_micro_usd=-cost, available_micro_usd=-cost).items():
            require(summary[field] == before[field] + delta, "summary_mismatch_" + field)
        require(summary["reserved_tokens"] == summary["reserved_micro_usd"] == 0, "hold_not_released")
        return dict(stream=stream, input_tokens=inp, output_tokens=out, cost_micro_usd=cost)

    def check(self, ident, expected, test):
        row = dict(test_id=ident, expected=expected, passed=False, evidence={"source": "gateway HTTP"})
        try:
            row["actual"] = test()
            row["passed"] = True
        except KeyError as exc:
            row["actual"] = "missing_field_" + str(exc.args[0])
        except Exception as exc:
            row["actual"] = str(exc) if isinstance(exc, AssertionError) else type(exc).__name__
        self.rows.append(row)

    def run(self):
        a, b = self.create("Alice"), self.create("Bob")
        alice, bob = [self.issue(a), self.issue(a)], [self.issue(b), self.issue(b)]
        ka, kb = alice[0]["api_key"], bob[0]["api_key"]
        usage = lambda key: self.get("/v1/usage", key)

        def isolation():
            with ThreadPoolExecutor(4) as pool:
                list(pool.map(lambda item: self.generate(item["api_key"]), alice + bob))
            for tenant, keys in [(a, alice), (b, bob)]:
                ledger = usage(keys[0]["api_key"])
                require({x["key_id"] for x in ledger["items"]} == {x["key_id"] for x in keys}, "wrong_keys")
                require(all(x["tenant_id"] == tenant for x in ledger["items"]), "wrong_tenant")
            for key, other in ((ka, b), (kb, a)):
                for field in ("tenant_id", "user_id"):
                    self.request("GET", f"/v1/usage?{field}={other}", key, expected=403)
            return {"tenants": 2, "keys": 4, "attributed": 4, "override_http": 403}

        def storage():
            listing = self.get(f"/admin/tenants/{a}/keys", self.admin)
            require(ka not in json.dumps(listing) and all("api_key" not in row for row in listing["items"]), "unmasked_key")
            self.request("GET", "/admin/tenants", ka, expected=401)
            self.request("PATCH", f"/admin/tenants/{b}", ka, {"status": "disabled"}, expected=401)
            return {"listing_masked": True, "admin_rejected": True}

        def rotation():
            old = alice[1]
            new = self.post("/admin/keys/" + old["key_id"] + "/rotate", {})
            require(new["replaced_key_id"] == old["key_id"] and new["replaced_status"] == "revoked",
                    "rotation_status")
            self.generate(old["api_key"], expected=401)
            self.generate(new["api_key"])
            require(new["key_id"] != old["key_id"] and any(row["key_id"] == old["key_id"] for row in usage(ka)["items"]), "rotation_history")
            return {"old_http": 401, "new_http": 200, "history_preserved": True}

        def rejected():
            tenant = self.create("Rejected")
            key = self.issue(tenant)
            expired = self.issue(tenant, expires_at="2020-01-01T00:00:00Z")
            self.generate(expired["api_key"], expected=401)
            self.post("/admin/keys/" + key["key_id"] + "/revoke", {})
            self.generate(key["api_key"], expected=401)
            fresh = self.issue(tenant)
            self.request("PATCH", f"/admin/tenants/{tenant}", self.admin, {"status": "disabled"})
            self.generate(fresh["api_key"], expected=403)
            require(not self.get("/admin/usage?tenant_id=" + tenant, self.admin)["items"], "unexpected_charge")
            return [401, 401, 403]

        def billing():
            account = self.create("Meter")
            key = self.issue(account)["api_key"]
            self.generate(key)
            self.generate(key, stream=True)
            ledger = usage(key)
            require(len(ledger["items"]) == 2 and all(
                (x["input_tokens"], x["output_tokens"], x["cost_micro_usd"]) == (100, 50, 500)
                for x in ledger["items"]), "wrong_amount")
            require(ledger["summary"]["balance_micro_usd"] == 99000, "wrong_balance")
            return [x["cost_micro_usd"] for x in ledger["items"]]

        def burst(same):
            tenant = self.create("Burst", balance_micro_usd=100000 if same else 500)
            key = self.issue(tenant)["api_key"]
            idem = secrets.token_hex(12) if same else None
            with ThreadPoolExecutor(20) as pool:
                codes = list(pool.map(lambda _: self.generate(key, expected=None, idem=idem).status_code, range(20)))
            expected = 409 if same else 402
            require(codes.count(200) == 1 and codes.count(expected) == 19,
                    f"unexpected_burst_statuses {dict(Counter(codes))}")
            if same:
                self.generate(key, expected=409, idem=idem, max_tokens=51)
            ledger = usage(key)
            require(len(ledger["items"]) == 1 and ledger["summary"]["reserved_micro_usd"] == 0
                    and ledger["summary"]["cost_micro_usd"] == 500, "incorrect_reservation")
            return {"200": 1, str(expected): 19, "cost": 500}

        def quotas():
            for field, cap, status in [("token_limit", 150, 402), ("rpm_limit", 1, 429)]:
                tenant = self.create("Limit", **{field: cap})
                self.generate(self.issue(tenant)["api_key"])
                reply = self.generate(self.issue(tenant)["api_key"], expected=status)
                if status == 429:
                    require("retry-after" in reply.headers, "missing_retry_after")
            return {"tokens": 402, "rpm": 429}

        def prices():
            tenant = self.create("Pricing")
            key = self.issue(tenant)["api_key"]
            original = self.get("/admin/pricing", self.admin)
            fields = ("model", "input_micro_usd_per_token", "output_micro_usd_per_token")
            self.generate(key)
            try:
                self.request("PUT", "/admin/pricing", self.admin, dict(zip(fields, (self.model, 4, 8))))
                self.generate(key)
            finally:
                self.request("PUT", "/admin/pricing", self.admin, {k: original[k] for k in fields})
            route = f"/admin/tenants/{tenant}/credits"
            idem = secrets.token_hex(12)
            for delta in (100, 100, 101):
                self.request("POST", route, self.admin, {"delta_micro_usd": delta, "reason": "verification"},
                             200 if delta == 100 else 409, idem)
            ledger = usage(key)
            require([x["cost_micro_usd"] for x in ledger["items"]] == [800, 500] and
                    len({x["pricing_version"] for x in ledger["items"]}) == 2, "history_changed")
            versions = self.get("/admin/pricing", self.admin)["items"]
            require([v["pricing_version"] for v in versions[1:3]] ==
                    [x["pricing_version"] for x in ledger["items"]], "missing_rate_history")
            for entry, rate in zip(ledger["items"], versions[1:3]):
                require(entry["cost_micro_usd"] == entry["input_tokens"] * rate["input_micro_usd_per_token"] +
                        entry["output_tokens"] * rate["output_micro_usd_per_token"], "historical_rate_mismatch")
            require(ledger["summary"]["cost_micro_usd"] == 1300 and
                    ledger["summary"]["balance_micro_usd"] == 98800, "summary_mismatch")
            return {"cost": 1300, "balance": 98800}

        def metering():
            calls = []
            for stream in (True, False):
                tenant = self.create("Reconcile")
                calls.append(self.reconcile(tenant, self.issue(tenant), stream=stream))
            return calls

        def live():
            benchmark = self.generate(self.key)
            require(any(x["request_id"] == benchmark.headers["x-request-id"] and x["status"] == "completed"
                        for x in usage(self.key)["items"]), "missing_benchmark_charge")
            before = usage(kb)["summary"]
            task = {"task": "Where is order A20417? Return order_id, status and eta_days.",
                    "tool_data": {"orders": {"A20417": {"status": "shipped", "eta_days": 3}}}}
            token = secrets.token_hex(12)
            result = self.request("POST", "/agent/run", ka, task, 200, token)
            self.request("POST", "/agent/run", ka, task, 409, token)
            trace = result.json()
            require(trace["answer"] == {"order_id": "A20417", "status": "shipped", "eta_days": 3}, "wrong_answer")
            rid = result.headers["x-request-id"]
            ledger = usage(ka)
            parent = next(x for x in ledger["items"] if x["request_id"] == rid)
            calls = [x for x in ledger["items"] if x["parent_request_id"] == rid]
            require(parent["cost_micro_usd"] == 0 and len(calls) == trace["usage"]["model_calls"] >= 2, "agent_ledger")
            require(sum(x["output_tokens"] for x in calls) == trace["usage"]["completion_tokens"], "agent_tokens")
            require(usage(kb)["summary"] == before, "bob_ledger")
            for key in (ka, kb):
                rows = usage(key)
                require(rows["summary"]["reserved_micro_usd"] == 0 and
                        sum(x["cost_micro_usd"] for x in rows["items"]) == rows["summary"]["cost_micro_usd"],
                        "live_summary")
            return {"model_calls": len(calls), "tenants": 2}

        self.check("01_isolation", "two tenants, four independently attributed calls", isolation)
        self.check("02_key_visibility", "masked list and denied ordinary admin access", storage)
        self.check("03_rotate", "new key works, history retained, old key rejected", rotation)
        self.check("04_revoke_expiry_disabled", "401,401,403 and no charges", rejected)
        self.check("metering", "independent users, SSE and JSON usage match pricing and both ledgers", metering)
        if self.suite == "mock":
            self.check("05_billing", "500 each for SSE and non-stream", billing)
            self.check("06_idempotency", "one charge for 20 retries and conflict on changed body", lambda: burst(True))
            self.check("07_reservation", "one admission out of 20, zero held after completion", lambda: burst(False))
            self.check("08_shared_quota", "402 and 429 with Retry-After across keys", quotas)
            self.check("11_pricing_credit", "immutable rates, one credit, reconciled totals", prices)
        else:
            self.check("12_live", "benchmark charge and an audited Agent tool round trip", live)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--suite", choices=["mock", "live"], required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    address = urlsplit(args.base_url)
    if not (address.scheme == "http" and address.port and ipaddress.ip_address(address.hostname).is_loopback
            and not (address.username or address.password or address.query or address.fragment or address.path.strip("/"))):
        parser.error("Use an explicit loopback HTTP origin for your own service")
    started = utc()
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    rows = []
    with httpx.Client(base_url=args.base_url, trust_env=False, timeout=60) as client:
        checks = None
        try:
            checks = Checks(client, os.environ, args.suite)
            rows = checks.rows
            checks.run()
        except Exception as exc:
            rows.append(dict(test_id="prerequisite", expected="reachable isolated service with matching engine",
                             actual=type(exc).__name__, passed=False, evidence={}))
        finally:
            if checks:
                for tenant in checks.created:
                    try:
                        checks.request("PATCH", f"/admin/tenants/{tenant}", checks.admin, {"status": "disabled"})
                    except Exception as exc:
                        rows.append(dict(test_id="cleanup", expected="disable test tenant",
                                         actual=type(exc).__name__, passed=False, evidence={}))
    skipped = sorted(set(range(1, 13)) - {int(row["test_id"][:2]) for row in rows if row["test_id"][:2].isdigit()})
    report = dict(schema="credential-service-test/1", suite=args.suite, commit_sha=sha, started_at=started,
                  finished_at=utc(), checks=rows, skipped=skipped, official_score=False)
    args.out.parent.mkdir(exist_ok=True, parents=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print({row["test_id"]: row["passed"] for row in rows})
    return 0 if rows and all(row["passed"] for row in rows) else 1


if __name__ == "__main__":
    sys.exit(main())

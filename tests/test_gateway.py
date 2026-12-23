import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import tempfile
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch

import httpx
import uvicorn

from server.admission import Admission
from server.app import factory
from server.config import MODEL_ID
from server.engine import Engine
from server.errors import ServiceError
from scripts.check_control_plane import Checks
from server.errors import ServiceError


class AdmissionTest(unittest.IsolatedAsyncioTestCase):
    async def test_full_queue_timeout_and_cancellation(self):
        admission = Admission(1, 1, .05)
        await admission.take()
        waiting = asyncio.create_task(admission.take())
        await asyncio.sleep(0)
        with self.assertRaises(ServiceError) as full:
            await admission.take()
        self.assertEqual(full.exception.status, 429)
        self.assertEqual(full.exception.headers["Retry-After"], "1")
        with self.assertRaises(ServiceError) as expired:
            await waiting
        self.assertEqual(expired.exception.status, 504)
        waiting = asyncio.create_task(admission.take())
        await asyncio.sleep(0)
        admission.release()
        waiting.cancel()
        try:
            await waiting
        except asyncio.CancelledError:
            pass
        else:
            admission.release()
        self.assertEqual(admission.active, 0)
        self.assertFalse(admission.queue)


class RemoteTokenizerTest(unittest.IsolatedAsyncioTestCase):
    async def test_bounded_tokenization(self):
        active = peak = 0

        async def respond(request):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(.01)
                return httpx.Response(200, json={"count": 100})
            finally:
                active -= 1

        with patch("server.engine.httpx.AsyncClient", return_value=httpx.AsyncClient(
                base_url="http://127.0.0.1", transport=httpx.MockTransport(respond))):
            engine = Engine(unittest.mock.Mock(fixture=True, engine_url="http://127.0.0.1"))
        async with engine.client:
            counts = await asyncio.gather(*(engine.tokenize({"messages": []}) for _ in range(20)))
        self.assertEqual(counts, [100] * 20)
        self.assertEqual(peak, 4)
        self.assertEqual(active, 0)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, body):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        self.respond({"data": [{"id": MODEL_ID}]})

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/tokenize":
            return self.respond({"count": 100})
        if self.path == "/abort_request":
            self.server.aborts.add(payload["rid"])
            return self.respond({"ok": True})
        self.server.calls.append(payload)
        usage = {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}
        if not payload["stream"]:
            self.respond({"choices": [{"message": {"content": self.server.answers.pop(0)}, "finish_reason": "stop"}],
                          "usage": usage})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        start = 'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\ndata: {"choices":[{"delta":{"content":"中"}}]}\n\n'.encode()
        split = start.index("中".encode()) + 1
        self.wfile.write(start[:split])
        self.wfile.flush()
        sleep(.01)
        self.wfile.write(start[split:])
        self.wfile.flush()
        if not self.server.gate.wait(5):
            return
        try:
            self.wfile.write(('data: {"choices":[{"delta":{"content":"文"}}]}\n\n'
                              'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                              'data: ' + json.dumps({"choices": [], "usage": usage}) + '\n\n').encode())
            if not self.server.truncate:
                self.wfile.write(b"data: [DONE]\n\n")
        except ConnectionError:
            pass


class GatewayTest(unittest.TestCase):
    def setUp(self):
        engine = self.engine = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        engine.gate = Event()
        engine.aborts = set()
        engine.calls = []
        engine.truncate = False
        engine.answers = []
        Thread(target=engine.serve_forever, daemon=True).start()
        self.addCleanup(engine.server_close)
        self.addCleanup(engine.shutdown)
        self.addCleanup(engine.gate.set)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        key = secrets.token_urlsafe(32)
        env = patch.dict(os.environ, API_KEY=key, ADMIN_API_KEY=secrets.token_urlsafe(32),
                         KEY_HASH_SECRET=secrets.token_urlsafe(32), DATA_DIR=directory.name,
                         ENGINE_BASE_URL=f"http://127.0.0.1:{engine.server_port}", LLM_CONTRACT_TEST="1")
        env.start()
        self.addCleanup(env.stop)
        app = self.app = factory()
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.addCleanup(sock.close)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False, loop="asyncio"))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(setattr, server, "should_exit", True)
        until = monotonic()+10
        while not server.started and monotonic() < until:
            sleep(.02)
        self.assertTrue(server.started)
        self.client = httpx.Client(base_url=f"http://127.0.0.1:{sock.getsockname()[1]}",
                                   headers={"Authorization": "Bearer " + key}, trust_env=False, timeout=3)
        self.addCleanup(self.client.close)
        self.body = {"messages": [{"role": "user", "content": "prompt"}], "model": MODEL_ID,
                     "response_format": {"type": "json_object"}, "stream": True, "max_tokens": 50,
                     "stream_options": {"include_usage": True}}

    def test_usage_scope(self):
        for query in ("tenant_id=other", "tenant_id=", "tenant_id=benchmark&tenant_id=other",
                      "user_id=other", "limit=1&tenant%5fid=other", "key_id=other"):
            with self.subTest(query=query):
                reply = self.client.get("/v1/usage?" + query)
                self.assertEqual(reply.status_code, 403)
                self.assertEqual(reply.json()["error"]["code"], "tenant_scope_forbidden")
        self.assertEqual(self.client.get("/v1/usage?limit=1").status_code, 200)
        self.assertEqual(self.client.get("/v1/usage?tenant_id=x", headers={"Authorization": "Bearer invalid"}).status_code, 401)
        self.assertEqual(self.client.get("/admin/usage?tenant_id=benchmark").status_code, 401)
        for field in ("tenant_id", "user_id", "cost", "usage"):
            reply = self.client.post("/v1/chat/completions", json={**self.body, field: "other"})
            self.assertEqual(reply.status_code, 422)
        self.assertEqual(self.engine.calls, [])

    def test_usage_reservation_and_hidden_stream_usage(self):
        def ledger():
            return self.client.get("/v1/usage").raise_for_status().json()

        initial = ledger()["summary"]["balance_micro_usd"]
        body = {k: v for k, v in self.body.items() if k != "stream_options"}
        with self.client.stream("POST", "/v1/chat/completions", json=body) as response:
            response.raise_for_status()
            during = ledger()
            self.engine.gate.set()
            data = response.read()
        self.assertEqual(during["summary"]["available_micro_usd"], initial - 500)
        self.assertEqual(during["items"][0]["reserved_micro_usd"], 500)
        self.assertNotIn(b'"usage"', data)
        self.assertTrue(data.rstrip().endswith(b"data: [DONE]"))
        self.assertEqual(self.engine.calls[0]["stream_options"], {"include_usage": True})
        after = ledger()
        self.assertEqual(after["summary"]["available_micro_usd"], initial - 500)
        self.assertEqual(after["summary"]["balance_micro_usd"], initial - 500)
        self.assertEqual(after["items"][0]["reserved_micro_usd"], 0)
        self.assertEqual(after["items"][0]["cost_micro_usd"], 500)
        self.assertEqual(after["items"][0]["request_id"], response.headers["x-request-id"])

    def test_rotation_across_admission(self):
        store = self.app.state.store
        old = store.issue("benchmark", "test", None)
        user = store.authenticate(old["api_key"])
        parent = store.reserve(user, "/agent/run", 0, 0)
        new = store.change_key(old["key_id"], rotate=True)
        with self.assertRaises(ServiceError) as denied:
            store.reserve(user, "/v1/chat/completions", 100, 50)
        self.assertEqual(denied.exception.status, 401)
        with self.assertRaises(ServiceError):
            store.reserve(store.authenticate(new["api_key"]), "/agent/model_call", 100, 50, parent=parent)
        child = store.reserve(user, "/agent/model_call", 100, 50, parent=parent)
        store.started(child)
        store.journal(child, (100, 50, 0))
        store.finish(child, "completed")
        store.finish(parent, "completed")
        with self.assertRaises(ServiceError):
            store.reserve(user, "/agent/model_call", 100, 50, parent=parent)
        ledger = store.usage("benchmark")
        self.assertEqual([row["key_id"] for row in ledger["items"]], [old["key_id"]]*2)
        self.assertEqual(ledger["summary"]["cost_micro_usd"], 500)
        self.assertEqual(ledger["summary"]["reserved_micro_usd"], 0)

    def test_distinct_tenants_and_both_usage_views(self):
        self.engine.answers = ["hello"]
        self.engine.gate.set()
        checks = Checks(self.client, os.environ, "mock")
        users = [checks.create("test") for _ in range(2)]
        keys = [checks.issue(user) for user in users]
        for i in (0, 1):
            call = checks.reconcile(users[i], keys[i], stream=i == 0)
            self.assertEqual(call["cost_micro_usd"], 500)
            checks.request("GET", "/v1/usage?tenant_id=" + users[1-i], keys[i]["api_key"], expected=403)
        self.assertEqual(self.client.get("/v1/usage").json()["items"], [])

    def test_price_snapshot_during_stream(self):
        checks = Checks(self.client, os.environ, "mock")
        previous = checks.get("/admin/pricing", checks.admin)["items"][0]
        with self.client.stream("POST", "/v1/chat/completions", json=self.body) as response:
            response.raise_for_status()
            new = checks.request("PUT", "/admin/pricing", checks.admin, {
                "model": MODEL_ID, "input_micro_usd_per_token": 4, "output_micro_usd_per_token": 8,
            }).json()
            self.engine.gate.set()
            self.assertIn(b"data: [DONE]", response.read())
        self.engine.answers = ["hello"]
        checks.generate(checks.key)
        rates = checks.get("/admin/pricing", checks.admin)
        self.assertEqual(rates["items"], [new, previous])
        self.assertEqual(rates["pricing_version"], new["pricing_version"])
        ledger = checks.get("/v1/usage?limit=500", checks.key)
        self.assertEqual({r["pricing_version"]: r["cost_micro_usd"] for r in ledger["items"]},
                         {new["pricing_version"]: 800, previous["pricing_version"]: 500})
        self.assertEqual(ledger["summary"]["cost_micro_usd"], 1300)

    def test_sse_before_release_and_fragmentation(self):
        t0 = monotonic()
        events = []
        with self.client.stream("POST", "/v1/chat/completions", json=self.body) as response:
            self.assertEqual(response.status_code, 200)
            for line in response.iter_lines():
                if not line.startswith("data: "):
                    continue
                data = line[6:]
                if data == "[DONE]":
                    events.append(["done", monotonic()-t0])
                    break
                event = json.loads(data)
                choice = (event.get("choices") or [{}])[0]
                piece = choice.get("delta", {}).get("content")
                if piece == "中":
                    self.assertFalse(self.engine.gate.is_set())
                    self.engine.gate.set()
                label = piece or choice.get("finish_reason") or ("usage" if event.get("usage") else "role")
                events.append([label, monotonic()-t0])
        self.assertEqual([row[0] for row in events], ["role", "中", "文", "stop", "usage", "done"])
        self.assertEqual(self.engine.calls[0]["response_format"], self.body["response_format"])
        self.assertEqual(self.client.get("/v1/usage").json()["summary"]["cost_micro_usd"], 500)
        if os.getenv("SSE_TIMELINE"):
            Path(os.environ["SSE_TIMELINE"]).write_text(json.dumps(
                {"source": "local CPU signal gate", "events_seconds": events}, indent=2) + "\n", encoding="utf-8")

    def test_truncated_stream(self):
        self.engine.truncate = True
        self.engine.gate.set()
        reply = self.client.post("/v1/chat/completions", json=self.body)
        self.assertIn("upstream_protocol", reply.text)
        self.assertNotIn("[DONE]", reply.text)
        self.assertIn(reply.headers["x-request-id"], self.engine.aborts)

    def test_stream_deadline(self):
        self.app.state.settings.options["request_timeout"] = .35
        result = self.client.post("/v1/chat/completions", json=self.body)
        self.assertIn("request_timeout", result.text)
        self.assertNotIn("[DONE]", result.text)
        self.assertIn(result.headers["x-request-id"], self.engine.aborts)
        self.assertEqual(self.client.get("/metrics").json()["active"], 0)

    def test_agent_ledger(self):
        self.engine.answers = ['{"name":"lookup_order","arguments":{"order_id":"Z9"}}',
                               '{"order_id":"Z9","status":"sent","eta_days":2}']
        body = {"task": "Where is order Z9?", "tool_data": {"orders": {"Z9": {"status": "sent", "eta_days": 2}}}}
        headers = {"Idempotency-Key": "two-calls"}
        reply = self.client.post("/agent/run", headers=headers, json=body)
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.json()["usage"], {"model_calls": 2, "completion_tokens": 100})
        self.assertEqual(self.client.post("/agent/run", headers=headers, json=body).status_code, 409)
        ledger = self.client.get("/v1/usage").json()
        self.assertEqual(ledger["summary"]["cost_micro_usd"], 1000)
        self.assertEqual(len(ledger["items"]), 3)
        self.assertEqual(sum(x["parent_request_id"] == reply.headers["x-request-id"] for x in ledger["items"]), 2)
        self.assertEqual(len(self.engine.calls), 2)

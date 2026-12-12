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

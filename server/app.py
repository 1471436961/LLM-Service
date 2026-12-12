from contextlib import asynccontextmanager, aclosing, suppress
from time import monotonic
from typing import Annotated, Literal
import asyncio
import importlib.metadata
import json
import logging
import os

import anyio
import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import Field, StrictInt
from starlette.responses import FileResponse, JSONResponse, StreamingResponse

from agent.orders import run
from control_plane.api import StrictBody, idempotency, own_usage, router, user
from control_plane.storage import Store, fingerprint
from server.admission import Admission
from server.config import ROOT, Settings
from server.engine import Engine, protocol, read_usage
from server.errors import ServiceError
from server.metrics import gpu_memory


LOG = logging.getLogger("uvicorn.error")


class Message(StrictBody):
    role: Literal["system", "user", "assistant"]
    content: Annotated[str, Field(max_length=131072)]


class StreamOptions(StrictBody):
    include_usage: bool = False


class Format(StrictBody):
    type: Literal["text", "json_object"]


class Chat(StrictBody):
    model: str
    messages: Annotated[list[Message], Field(min_length=1, max_length=128)]
    max_tokens: Annotated[StrictInt, Field(ge=1, le=4096)] = 256
    stream: bool = False
    stream_options: StreamOptions | None = None
    temperature: Annotated[float, Field(ge=0, le=2)] = 0
    response_format: Format | None = None


class Order(StrictBody):
    status: Annotated[str, Field(max_length=512)]
    eta_days: StrictInt | None


class ToolData(StrictBody):
    orders: Annotated[dict[str, Order], Field(max_length=100)]


class AgentTask(StrictBody):
    task: Annotated[str, Field(min_length=1, max_length=8192)]
    tool_data: ToolData


def error_response(error, request_id=None):
    headers = dict(error.headers)
    rid = error.request_id or request_id
    if rid:
        headers["X-Request-ID"] = rid
    return JSONResponse(error.body(), status_code=error.status, headers=headers)


def encode(value):
    data = value if value == "[DONE]" else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return ("data: " + data + "\n\n").encode()


async def disconnect(request, operation):
    """Cancel HTTP work on disconnect even before the first response byte."""
    running = asyncio.create_task(operation)
    async def watch():
        while (await request.receive())["type"] != "http.disconnect":
            pass
    watcher = asyncio.create_task(watch())
    try:
        await asyncio.wait((running, watcher), return_when=asyncio.FIRST_COMPLETED)
        if watcher.done() and not running.done():
            running.cancel()
        try:
            return await running
        except asyncio.CancelledError:
            if watcher.done():
                raise ServiceError(499, "client_disconnected", "Client disconnected") from None
            raise
    finally:
        watcher.cancel()
        running.cancel()
        with suppress(asyncio.CancelledError):
            await watcher


class StreamResponse(StreamingResponse):
    def __init__(self, generate):
        super().__init__((), media_type="text/event-stream",
                         headers={"Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"})
        self.generate = generate

    async def stream_response(self, send):
        started = False
        rid = None
        try:
            async with aclosing(self.generate()) as source:
                async for rid, data in source:
                    if not started:
                        self.headers["X-Request-ID"] = rid
                        await send({"type": "http.response.start", "status": 200, "headers": self.raw_headers})
                        started = True
                    await send({"type": "http.response.body", "body": encode(data), "more_body": True})
        except ServiceError as error:
            if not started:
                response = error_response(error, rid)
                await send_response(response, send)
                return
            await send({"type": "http.response.body", "body": encode(error.body()), "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})


async def send_response(response, send):
    await send({"type": "http.response.start", "status": response.status_code, "headers": response.raw_headers})
    await send({"type": "http.response.body", "body": response.body})


class Generation:
    def __init__(self, request, identity, body, route, token=None, parent=None):
        self.state = request.app.state
        self.identity = identity
        self.body = body
        self.route = route
        self.token = token
        self.parent = parent
        self.rid = None
        self.launched = False
        self.outcome = "failed"

    @asynccontextmanager
    async def admitted(self):
        state = self.state
        if self.body["model"] != state.settings.model:
            raise ServiceError(404, "model_not_found", "Unknown model")
        await state.admission.take()
        begin = monotonic()
        try:
            input_tokens = await state.engine.tokenize(self.body)
            output_tokens = self.body["max_tokens"]
            if input_tokens + output_tokens > state.settings.options["context_length"]:
                raise ServiceError(400, "context_length_exceeded", "Input and output cap exceed context length")
            self.rid = state.store.reserve(self.identity, self.route, input_tokens, output_tokens,
                                           self.token, fingerprint(self.body), self.parent)
            state.store.started(self.rid)
            self.launched = True
            yield
        except (asyncio.CancelledError, GeneratorExit):
            self.outcome = "cancelled"
            raise
        except (TimeoutError, httpx.TimeoutException):
            self.outcome = "timed_out"
            raise ServiceError(504, "request_timeout", "Inference request timed out", request_id=self.rid) from None
        except httpx.HTTPError:
            raise ServiceError(503, "engine_unavailable", "Inference engine unavailable", request_id=self.rid) from None
        except ServiceError as error:
            self.outcome = {504: "timed_out", 429: "rejected", 402: "rejected"}.get(error.status, "failed")
            error.request_id = error.request_id or self.rid
            raise
        finally:
            state.admission.counters[self.outcome] += 1
            state.admission.request_ms += (monotonic() - begin) * 1000
            try:
                with anyio.CancelScope(shield=True):
                    if self.launched and self.outcome != "completed":
                        ack = await state.engine.abort(self.rid)
                        if ack:
                            state.admission.counters["abort_acknowledged"] += 1
                        LOG.info("Abort rid=%s acknowledged=%s", self.rid, ack)
                    if self.rid:
                        state.store.finish(self.rid, self.outcome)
            finally:
                state.admission.release()

    async def nonstream(self):
        async with self.admitted():
            async with asyncio.timeout(self.state.settings.options["request_timeout"]):
                payload = await self.state.engine.complete(self.body, self.rid)
                usage = read_usage(payload.get("usage"))
                self.state.store.journal(self.rid, usage)
                self.outcome = "completed"
        return payload, self.rid

    async def stream(self):
        usage_seen = finished = content = False
        include = (self.body.get("stream_options") or {}).get("include_usage", False)
        async with self.admitted():
            async with asyncio.timeout(self.state.settings.options["request_timeout"]):
                async with aclosing(self.state.engine.events(self.body, self.rid)) as events:
                    async for item in events:
                        if item == "[DONE]":
                            if not (content and finished and usage_seen):
                                raise protocol()
                            # Durable settlement precedes the client-visible terminal event.
                            self.outcome = "completed"
                            break
                        choices = item.get("choices")
                        if not isinstance(choices, list) or len(choices) > 1 or (choices and not isinstance(choices[0], dict)):
                            raise protocol()
                        if choices:
                            delta = choices[0].get("delta") or {}
                            if not isinstance(delta, dict):
                                raise protocol()
                            piece = delta.get("content")
                            if piece is not None and not isinstance(piece, str):
                                raise protocol()
                            content |= bool(piece)
                            finished |= bool(choices[0].get("finish_reason"))
                        if item.get("usage") is not None:
                            self.state.store.journal(self.rid, read_usage(item["usage"]))
                            usage_seen = True
                            if not include:
                                if not choices:
                                    continue
                                item.pop("usage")
                        yield self.rid, item
        yield self.rid, "[DONE]"


def factory():
    settings = Settings()

    @asynccontextmanager
    async def lifespan(app):
        key = os.getenv("API_KEY", "")
        pepper = os.getenv("KEY_HASH_SECRET", "")
        admin = os.getenv("ADMIN_API_KEY", "")
        if not key or key == admin:
            raise RuntimeError("Configure API_KEY and distinct admin credentials with KEY_HASH_SECRET")
        if not pepper:
            admin = None
            # Compatibility for callers provisioning only API_KEY. Keep the derivation
            # stable on restart, and disable the admin surface without its own secret.
            import hashlib
            pepper = hashlib.sha256(("inference-only:" + key).encode()).hexdigest()
        app.state.admin_key = admin or None
        if not admin:
            LOG.warning("Management API disabled: set both ADMIN_API_KEY and KEY_HASH_SECRET")
        app.state.store = Store(settings.data_dir, settings.model, pepper, key)
        app.state.engine = Engine(settings)
        app.state.admission = Admission(*(settings.options[k] for k in
                                         ("gateway_slots", "gateway_queue", "queue_timeout")))
        app.state.settings = settings
        try:
            yield
        finally:
            await app.state.engine.client.aclose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(router)
    app.get("/v1/usage")(own_usage)

    @app.middleware("http")
    async def security_headers(request, call_next):
        response = await call_next(request)
        if request.url.path.startswith(("/admin/", "/v1/", "/agent/")):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(ServiceError)
    async def on_service_error(_request, error):
        return error_response(error)

    @app.exception_handler(RequestValidationError)
    async def on_validation_error(_request, _error):
        return error_response(ServiceError(422, "invalid_request", "Request does not match the interface contract"))

    @app.get("/healthz")
    async def health(request: Request):
        ready = await request.app.state.engine.ready()
        return JSONResponse({"status": "ready" if ready else "unavailable"}, status_code=200 if ready else 503)

    @app.get("/info")
    async def info(_identity=Depends(user)):
        return {"contract": "llm-lab/1.0", "model_id": settings.model, "model_revision": settings.revision,
                "engine": "controller-mock" if settings.fixture else "sglang",
                "engine_version": "1" if settings.fixture else importlib.metadata.version("sglang"),
                "profile": settings.profile, "config": settings.options}

    @app.get("/v1/models")
    async def models(_identity=Depends(user)):
        return {"object": "list", "data": [{"id": settings.model, "object": "model"}]}

    @app.get("/metrics")
    async def metrics(request: Request, _identity=Depends(user)):
        counters = request.app.state.admission.snapshot()
        counters["gpu_memory"] = None if settings.fixture else await gpu_memory()
        return counters

    @app.get("/console")
    async def console():
        return FileResponse(ROOT / "console" / "index.html", headers={"Cache-Control": "no-store"})

    @app.post("/v1/chat/completions")
    async def chat(request: Request, body: Chat, identity=Depends(user)):
        gen = Generation(request, identity, body.model_dump(exclude_none=True),
                         "/v1/chat/completions", idempotency(request))
        if body.stream:
            return StreamResponse(gen.stream)
        result, rid = await disconnect(request, gen.nonstream())
        return JSONResponse(result, headers={"X-Request-ID": rid, "Cache-Control": "no-store"})

    @app.post("/agent/run")
    async def agent(request: Request, body: AgentTask, identity=Depends(user)):
        store = request.app.state.store
        parent = store.reserve(identity, "/agent/run", 0, 0, idempotency(request),
                               fingerprint(body.model_dump()))
        async def infer(messages, cap):
            generation = Generation(request, identity,
                                    {"model": settings.model, "messages": messages, "max_tokens": cap,
                                     "temperature": 0, "stream": False, "response_format": {"type": "json_object"}},
                                    "/agent/model_call", parent=parent)
            payload, _ = await generation.nonstream()
            return payload["choices"][0]["message"]["content"], payload["usage"]["completion_tokens"]
        outcome = "failed"
        try:
            result = await disconnect(request, run(body.task, body.tool_data.model_dump()["orders"], infer))
            outcome = "completed"
        finally:
            store.finish(parent, outcome)
        return JSONResponse(result, headers={"X-Request-ID": parent, "Cache-Control": "no-store"})

    return app

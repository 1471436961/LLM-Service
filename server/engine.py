import asyncio
import json

import httpx

from server.errors import ServiceError


def protocol():
    return ServiceError(502, "upstream_protocol", "Invalid inference engine response")


def read_usage(value):
    if not isinstance(value, dict):
        raise protocol()
    details = value.get("prompt_tokens_details") or {}
    if not isinstance(details, dict):
        raise protocol()
    usage = (value.get("prompt_tokens"), value.get("completion_tokens"), details.get("cached_tokens", 0) or 0)
    if any(type(n) is not int or n < 0 for n in usage):
        raise protocol()
    return usage


class Engine:
    def __init__(self, settings):
        self.settings = settings
        self.client = httpx.AsyncClient(base_url=settings.engine_url, trust_env=False, timeout=10.0,
                                        limits=httpx.Limits(max_connections=200, max_keepalive_connections=64))
        self.tokenizer = None
        if settings.fixture:
            # The controller uses a small HTTP listener for remote tokenization.
            # Bound this fan-out independently of generation and tenant admission.
            self.tokenize_slots = asyncio.Semaphore(4)
        else:
            from transformers import AutoTokenizer
            self.tokenizer = AutoTokenizer.from_pretrained(
                settings.model, revision=settings.revision, local_files_only=True,
            )

    async def ready(self):
        try:
            # SGLang 0.5.9 polls generation at one-second intervals.
            response = await self.client.get("/health", timeout=3)
            if response.status_code != 200:
                return False
            models = await self.client.get("/v1/models", timeout=1)
            return models.status_code == 200 and any(
                m.get("id") == self.settings.model for m in models.json().get("data", [])
            )
        except (httpx.HTTPError, ValueError, AttributeError):
            return False

    async def tokenize(self, payload):
        if self.settings.fixture:
            async with asyncio.timeout(3), self.tokenize_slots:
                response = await self.client.post("/tokenize", json={"messages": payload["messages"]}, timeout=3)
            self.ensure(response)
            count = response.json().get("count")
            if type(count) is not int or count < 1:
                raise protocol()
            return count
        try:
            return len(self.tokenizer.apply_chat_template(payload["messages"], tokenize=True, add_generation_prompt=True))
        except (ValueError, TypeError) as exc:
            raise ServiceError(400, "invalid_messages", "Unable to apply the model chat template") from exc

    @staticmethod
    def ensure(response):
        if response.status_code == 503:
            raise ServiceError(503, "engine_unavailable", "Inference engine unavailable")
        if response.status_code in (408, 504):
            raise ServiceError(504, "upstream_timeout", "Inference engine timed out")
        if not response.is_success:
            raise protocol()

    async def complete(self, body, rid):
        res = await self.client.post("/v1/chat/completions", json={**body, "rid": rid}, timeout=None)
        self.ensure(res)
        try:
            result = res.json()
            choice = result["choices"][0]
            if not isinstance(choice["message"]["content"], str) or not choice["finish_reason"]:
                raise protocol()
            return result
        except (TypeError, IndexError, ValueError, KeyError):
            raise protocol() from None

    async def events(self, body, rid):
        request = {**body, "rid": rid, "stream_options": {"include_usage": True}}
        async with self.client.stream("POST", "/v1/chat/completions", json=request, timeout=None) as response:
            self.ensure(response)
            if "text/event-stream" not in response.headers.get("content-type", "").lower():
                raise protocol()
            data = []
            async for line in response.aiter_lines():
                if line.startswith("data:"):
                    data.append(line[5:].lstrip(" "))
                elif not line and data:
                    event = "\n".join(data)
                    data.clear()
                    if event == "[DONE]":
                        yield event
                        return
                    try:
                        value = json.loads(event)
                    except ValueError:
                        raise protocol() from None
                    if not isinstance(value, dict) or "error" in value:
                        error = value.get("error") if isinstance(value, dict) else None
                        if isinstance(error, dict) and error.get("code") in ("request_timeout", "upstream_timeout"):
                            raise ServiceError(504, "upstream_timeout", "Inference stream timed out")
                        raise protocol()
                    yield value
            raise protocol()

    async def abort(self, rid):
        try:
            response = await self.client.post("/abort_request", json={"rid": rid}, timeout=2)
            return response.is_success
        except httpx.HTTPError:
            return False

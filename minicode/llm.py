"""Model-agnostic LLM layer.

Internal message format (provider independent):
  {"role": "system"|"user"|"assistant"|"tool", "content": str,
   "tool_calls": [ToolCall...]  (assistant only),
   "tool_call_id": str, "name": str  (tool only)}

Two real adapters cover every provider in the proposal:
  * OpenAICompatProvider -> Gemini, Groq, OpenRouter, Ollama, OpenAI
  * AnthropicProvider    -> Claude
plus MockProvider for offline unit tests.
Only the Python standard library is used (urllib), so nothing needs installing.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

USER_AGENT = "minicode/0.1"

PRESETS = {
    "gemini": {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
               "key_env": "GEMINI_API_KEY", "model": "gemini-3.8-flash"},
    "groq": {"base_url": "https://api.groq.com/openai/v1",
             "key_env": "GROQ_API_KEY", "model": "openai/gpt-oss-120b"},
    "openrouter": {"base_url": "https://openrouter.ai/api/v1",
                   "key_env": "OPENROUTER_API_KEY", "model": "meta-llama/llama-3.3-70b-instruct:free"},
    "ollama": {"base_url": "http://localhost:11434/v1", "key_env": None, "model": "qwen2.5-coder:7b"},
    "openai": {"base_url": "https://api.openai.com/v1", "key_env": "OPENAI_API_KEY", "model": "gpt-4o-mini"},
    "anthropic": {"base_url": "https://api.anthropic.com/v1", "key_env": "ANTHROPIC_API_KEY",
                  "model": "claude-sonnet-5-5"},
}


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict
    raw: dict | None = None  # provider-specific payload echoed back (e.g. Gemini thought signatures)


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class Response:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)


class LLMError(RuntimeError):
    pass


class QuotaError(LLMError):
    """Daily / hard quota exhausted: retrying won't help, switch model or key."""


class SlowModelError(LLMError):
    """The model keeps timing out (overloaded): switch to another model instead of waiting."""


def _post(url: str, payload: dict, headers: dict, retries: int = 4, timeout: int | None = None,
          max_timeouts: int = 2) -> dict:
    timeout = timeout or int(os.environ.get("MINICODE_TIMEOUT", "45"))
    data = json.dumps(payload).encode()
    hdrs = {"Content-Type": "application/json", "User-Agent": USER_AGENT, **headers}
    timeouts = 0
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                out = json.load(r)
            if os.environ.get("MINICODE_DEBUG"):
                print(f"    [llm {payload.get('model')} {time.time() - t0:.1f}s]", flush=True)
            return out
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")[:1500]
            if e.code == 429 and any(s in body for s in ("per day", "PerDay", "limit: 0", "insufficient_quota")):
                raise QuotaError(f"Quota exhausted for {payload.get('model')}") from None
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(min(2 ** attempt * 3, 40))  # back off for free-tier rate limits
                continue
            raise LLMError(f"HTTP {e.code} from {url}: {body}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            is_timeout = isinstance(e, TimeoutError) or "timed out" in str(getattr(e, "reason", e))
            if is_timeout:
                timeouts += 1
                if timeouts >= max_timeouts:  # an overloaded model rarely recovers within seconds
                    raise SlowModelError(f"{payload.get('model')} did not respond within {timeout}s") from None
            if attempt < retries:
                time.sleep(2)
                continue
            raise LLMError(f"Network error calling {url}: {getattr(e, 'reason', e)}") from None
    raise LLMError("unreachable")


class LLMProvider:
    name = "base"
    model = ""

    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> Response:
        raise NotImplementedError


class OpenAICompatProvider(LLMProvider):
    def __init__(self, base_url: str, model: str, api_key: str | None = None, name: str = "openai-compat",
                 temperature: float = 0.2):
        self.base_url, self.model, self.api_key, self.name = base_url.rstrip("/"), model, api_key, name
        self.temperature = temperature
        self.timeout: int | None = None  # per-request seconds (None = MINICODE_TIMEOUT / 45)
        self.max_timeouts = 2            # timeouts before giving up on this model (1 inside fallback chains)

    def _convert(self, messages: list[dict]) -> list[dict]:
        out = []
        for m in messages:
            if m["role"] == "assistant" and m.get("tool_calls"):
                calls = []
                for tc in m["tool_calls"]:
                    c = dict(tc.raw) if tc.raw else {}
                    c.update({"id": tc.id, "type": "function",
                              "function": {"name": tc.name, "arguments": json.dumps(tc.args)}})
                    calls.append(c)
                out.append({"role": "assistant", "content": m.get("content") or "", "tool_calls": calls})
            elif m["role"] == "tool":
                out.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]})
            else:
                out.append({"role": m["role"], "content": m["content"]})
        return out

    def chat(self, messages, tools=None) -> Response:
        payload = {"model": self.model, "messages": self._convert(messages), "temperature": self.temperature}
        if tools:
            payload["tools"] = [{"type": "function", "function": t} for t in tools]
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        # Weaker models sometimes emit a malformed tool call, which the provider rejects with HTTP 400
        # (e.g. Groq "tool_use_failed"). The output is sampled, so retry a few times with more randomness.
        for attempt in range(4):
            try:
                d = _post(f"{self.base_url}/chat/completions", payload, headers, timeout=self.timeout,
                          max_timeouts=self.max_timeouts)
                break
            except LLMError as e:
                bad_tool_call = "HTTP 400" in str(e) and any(
                    s in str(e) for s in ("tool_use_failed", "Tool call validation", "Parsing failed",
                                          "failed to call a function", "tool call validation"))
                if not bad_tool_call or attempt == 3:
                    raise
                payload["temperature"] = min(1.0, self.temperature + 0.3 * (attempt + 1))
                if os.environ.get("MINICODE_DEBUG"):
                    print(f"    [malformed tool call from {self.model}, retry {attempt + 1}]", flush=True)
        if "choices" not in d or not d["choices"]:
            raise LLMError(f"Bad response: {json.dumps(d)[:500]}")
        msg = d["choices"][0]["message"]
        calls = []
        for i, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function", {})
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {"_invalid_json": fn.get("arguments")}
            raw = {k: v for k, v in tc.items() if k not in ("id", "type", "function", "index")}
            calls.append(ToolCall(tc.get("id") or f"call_{i}", fn.get("name", ""), args, raw or None))
        u = d.get("usage") or {}
        return Response(msg.get("content") or "", calls,
                        Usage(u.get("prompt_tokens", 0) or 0, u.get("completion_tokens", 0) or 0))


class AnthropicProvider(LLMProvider):
    def __init__(self, model: str, api_key: str, base_url: str = "https://api.anthropic.com/v1",
                 max_tokens: int = 4096):
        self.model, self.api_key, self.base_url, self.max_tokens, self.name = model, api_key, base_url, max_tokens, "anthropic"

    def chat(self, messages, tools=None) -> Response:
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        conv: list[dict] = []
        for m in messages:
            if m["role"] == "system":
                continue
            if m["role"] == "tool":
                block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
                if conv and conv[-1]["role"] == "user" and isinstance(conv[-1]["content"], list):
                    conv[-1]["content"].append(block)
                else:
                    conv.append({"role": "user", "content": [block]})
            elif m["role"] == "assistant":
                blocks = [{"type": "text", "text": m["content"]}] if m.get("content") else []
                blocks += [{"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.args}
                           for tc in m.get("tool_calls") or []]
                conv.append({"role": "assistant", "content": blocks or [{"type": "text", "text": "..."}]})
            else:
                conv.append({"role": "user", "content": m["content"]})
        payload = {"model": self.model, "max_tokens": self.max_tokens, "system": system, "messages": conv}
        if tools:
            payload["tools"] = [{"name": t["name"], "description": t["description"],
                                 "input_schema": t["parameters"]} for t in tools]
        d = _post(f"{self.base_url}/messages", payload,
                  {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"})
        text = "".join(b.get("text", "") for b in d.get("content", []) if b["type"] == "text")
        calls = [ToolCall(b["id"], b["name"], b.get("input") or {}) for b in d.get("content", [])
                 if b["type"] == "tool_use"]
        u = d.get("usage", {})
        return Response(text, calls, Usage(u.get("input_tokens", 0), u.get("output_tokens", 0)))


class MockProvider(LLMProvider):
    """Returns scripted responses, for tests. Each item: str (final text) or list of (tool_name, args)."""

    def __init__(self, script: list):
        self.script, self.calls, self.name, self.model = list(script), [], "mock", "mock"

    def chat(self, messages, tools=None) -> Response:
        self.calls.append([dict(m) for m in messages])
        if not self.script:
            return Response("done")
        step = self.script.pop(0)
        if isinstance(step, str):
            return Response(step, usage=Usage(10, 5))
        return Response("", [ToolCall(f"c{len(self.calls)}_{i}", n, a) for i, (n, a) in enumerate(step)],
                        Usage(10, 5))


# Groq models for "auto", in order: Qwen was the most efficient in our benchmark (~10 calls/bug),
# GPT-OSS 120B the strongest, 20B a last resort. Each has its own daily quota.
GROQ_MODELS = ["qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b"]

GEMINI_FREE_MODELS = ["gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.6-flash", "gemini-3.5-flash",
                      "gemini-3-flash-preview", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
                      "gemini-flash-lite-latest"]


_EXHAUSTED: set[tuple[str, str]] = set()  # (model, key suffix) known to be out of quota this run


class FallbackProvider(LLMProvider):
    """Tries providers in order; when one runs out of quota (or keeps failing) it moves to the next."""

    def __init__(self, providers: list[LLMProvider], on_switch=None):
        self.providers, self.i = providers, 0
        self.on_switch = on_switch  # callback(old_model, new_model, reason) - lets UIs show what's happening

    @property
    def current(self):
        return self.providers[self.i]

    @property
    def name(self):
        return self.current.name

    @property
    def model(self):
        return self.current.model

    def chat(self, messages, tools=None) -> Response:
        last = None
        while self.i < len(self.providers):
            tag = (self.current.model, str(getattr(self.current, "api_key", ""))[-6:])
            if tag in _EXHAUSTED and self.i < len(self.providers) - 1:
                self.i += 1
                continue
            try:
                return self.current.chat(messages, tools)
            except LLMError as e:
                last = e
                bad_key = any(f"HTTP {c}" in str(e) for c in (401, 403))  # revoked / invalid key
                if isinstance(e, (QuotaError, SlowModelError)) or bad_key:
                    _EXHAUSTED.add(tag)  # skip it for the rest of this session
                if not isinstance(e, QuotaError) and not bad_key and "HTTP 4" in str(e) \
                        and "HTTP 429" not in str(e) and "HTTP 404" not in str(e):
                    raise  # a real request error (bad payload) - switching won't help
                old = self.current.model
                self.i += 1
                new = self.current.model if self.i < len(self.providers) else None
                reason = "out of quota" if isinstance(e, QuotaError) else (
                    "not responding" if isinstance(e, SlowModelError) else str(e)[:60])
                if self.on_switch:
                    self.on_switch(old, new, reason)
                else:
                    print(f"    [switching model: {old} unavailable ({reason})]", flush=True)
        self.i = len(self.providers) - 1
        raise LLMError(f"All models in the fallback chain failed. Last error: {last}")


class CascadeProvider(LLMProvider):
    """Model cascade: tiers ordered from cheap/fast to strong. Every agent shares ONE instance, so an
    escalation applies to the whole team at once. Escalates when asked to (tests failed, reviewer
    rejected - decided by the Orchestrator) and automatically when the current tier errors out.
    Tiers should use the same provider family (message formats carry provider-specific extras)."""

    def __init__(self, tiers: list[LLMProvider], on_escalate=None):
        if not tiers:
            raise LLMError("cascade needs at least one model")
        self.tiers, self.level, self.on_escalate = tiers, 0, on_escalate

    @property
    def current(self):
        return self.tiers[self.level]

    @property
    def name(self):
        return self.current.name

    @property
    def model(self):
        return self.current.model

    def can_escalate(self) -> bool:
        return self.level < len(self.tiers) - 1

    def escalate(self, reason: str) -> bool:
        if not self.can_escalate():
            return False
        self.level += 1
        if self.on_escalate:
            self.on_escalate(self.model, reason)
        return True

    def chat(self, messages, tools=None) -> Response:
        while True:
            try:
                return self.current.chat(messages, tools)
            except LLMError as e:
                failed = self.model
                if not self.escalate(f"{failed} failed ({str(e)[:80]})"):
                    raise


def make_provider(spec: dict | str | list) -> LLMProvider:
    """spec: "gemini" | "gemini:model-name" | {"provider": ..., "model": ..., "base_url": ..., "api_key": ...}
    | a list of specs (fallback chain). Several keys: GEMINI_API_KEYS="key1,key2" (comma separated)."""
    if isinstance(spec, list):
        return FallbackProvider([make_provider(s) for s in spec])
    if spec == "auto":  # every provider that has a key: Groq first (fast, bigger free quota), then Gemini
        chain: list[LLMProvider] = []
        # several Groq keys (e.g. one per team member): GROQ_API_KEYS="key1,key2" and/or GROQ_API_KEY
        groq_keys = [k.strip() for k in os.environ.get("GROQ_API_KEYS", "").split(",") if k.strip()]
        if os.environ.get("GROQ_API_KEY", "").strip() and os.environ["GROQ_API_KEY"].strip() not in groq_keys:
            groq_keys.insert(0, os.environ["GROQ_API_KEY"].strip())
        for m in GROQ_MODELS:          # same model on the next key first, so behaviour stays consistent
            for k in groq_keys:
                p = make_provider({"provider": "groq", "model": m, "api_key": k})
                p.timeout, p.max_timeouts = int(os.environ.get("MINICODE_FALLBACK_TIMEOUT", "25")), 1
                chain.append(p)
        if os.environ.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEYS"):
            chain.append(make_provider("gemini"))
        if not chain:
            raise LLMError("No API key found: set GROQ_API_KEY or GEMINI_API_KEY (or choose another model)")
        return FallbackProvider(chain)
    if spec == "gemini":  # free tier: ~20 req/day per model per key -> chain models x keys
        keys = [k.strip() for k in os.environ.get("GEMINI_API_KEYS", "").split(",") if k.strip()]
        keys = keys or ([os.environ["GEMINI_API_KEY"]] if os.environ.get("GEMINI_API_KEY") else [])
        if not keys:
            raise LLMError("Missing API key: set environment variable GEMINI_API_KEY")
        chain = [make_provider({"provider": "gemini", "model": m, "api_key": k})
                 for k in keys for m in GEMINI_FREE_MODELS]
        for p in chain:  # with 7 alternatives, don't wait long on a model that is hanging
            p.timeout = int(os.environ.get("MINICODE_FALLBACK_TIMEOUT", "25"))
            p.max_timeouts = 1
        return FallbackProvider(chain)
    if isinstance(spec, str):
        prov, _, model = spec.partition(":")
        spec = {"provider": prov, **({"model": model} if model else {})}
    prov = spec.get("provider", "gemini")
    if prov == "mock":
        m = MockProvider(spec.get("script", []))
        m.model = spec.get("model", "mock")
        return m
    preset = PRESETS.get(prov, {})
    base_url = spec.get("base_url") or preset.get("base_url")
    model = spec.get("model") or preset.get("model")
    key_env = spec.get("key_env") or preset.get("key_env")
    key = spec.get("api_key") or (os.environ.get(key_env) if key_env else None)
    if not base_url:
        raise LLMError(f"Unknown provider '{prov}' and no base_url given")
    if key_env and not key:
        raise LLMError(f"Missing API key: set environment variable {key_env}")
    if prov == "anthropic":
        return AnthropicProvider(model, key, base_url)
    return OpenAICompatProvider(base_url, model, key, name=prov)

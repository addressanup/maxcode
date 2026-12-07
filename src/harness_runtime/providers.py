"""Provider adapters: pinned model profiles, request rendering, transport.

The outbound adapter consumes a small canonical invocation and a pinned model
profile; the inbound side normalizes each provider's wire shape into one
result. Credentials reach only this module, at dispatch, and are held in
memory for the request. See docs/model-independent-session-architecture.md
(boundary adapters) and docs/artifacts/changes/model-evaluation-plan.md.

Canonical invocation shape (v0, validated by validate_invocation):

    {"instructions": "system-tier text",
     "items": [{"role": "user"|"assistant",
                "content": [{"type": "text", "text": "..."} |
                            {"type": "tool_call", "id": str, "name": str,
                             "input": object} |
                            {"type": "opaque", "provider": str, "blob": object}]},
               {"type": "tool_result", "call_id": str,
                "content": [{"type": "text", "text": "..."}]},
               {"type": "opaque", "provider": "openai"|"anthropic",
                "blob": object}],
     "tools": [{"name": str, "description": str, "parameters": {jsonschema}}]}

Opaque blocks are provider-scoped continuations (encrypted reasoning items,
signed thinking blocks): they pass back only to their originating provider's
adapter, unchanged and in place. A top-level opaque item is a whole provider
input item (OpenAI only); an opaque content block belongs inside its
assistant turn.
"""

import contextlib
import contextvars
import json
import urllib.error
import urllib.request
from typing import Optional

from harness_state import InvalidSnapshot, NotFound, StateError
from .credentials import CredentialUnavailable, describe, read_secret

REQUEST_TIMEOUT_SECONDS = 120
OPENAI_BASE_URL = "https://api.openai.com"
ANTHROPIC_BASE_URL = "https://api.anthropic.com"
ANTHROPIC_VERSION = "2023-06-01"


class ProviderError(StateError):
    """A failed provider call; `code` carries the machine-readable reason."""

    code = "provider_error"

    def __init__(self, message, *, reason=None, status=None, retry_after=None):
        super().__init__(message)
        self.code = self.reason = reason or "provider_error"
        self.status = status
        self.retry_after = retry_after


class ModelProfile(dict):
    """A pinned model profile: provider wire details plus evaluated config."""

    def __init__(self, **fields):
        super().__init__(fields)
        self.required = ("id", "provider", "api", "model", "usable_window_tokens",
                         "output_limit_tokens", "counting", "credential_modes",
                         "reasoning_efforts", "default_effort")
        missing = [key for key in self.required if key not in self]
        if missing:
            raise InvalidSnapshot("Model profile misses fields: %s" % ", ".join(missing))

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name)


# Pinned by the model evaluation plan. `harness_configuration` records each
# model's evaluated setup; nothing may inherit a configuration across models.
# The staged-context policy pins the study's starting thresholds (soft 0.60,
# hard 0.85, recent 0.30 of the usable window, ≥2 recent turns verbatim,
# single results truncated at 24k characters) until the evaluation replaces
# them per model — they are starting values, not normative constants.
def _context_policy(window_tokens):
    return {"window_tokens": window_tokens, "soft_permille": 600,
            "hard_permille": 850, "recent_permille": 300, "recent_turns": 2,
            "bulky_tokens": 2048, "summary_tokens": 4096,
            "truncate_chars": 24_000, "stub_excerpt_chars": 512}


PROFILES = {
    "gpt-6.1-sol": ModelProfile(
        id="gpt-6.1-sol", provider="openai", api="responses", model="gpt-6.1-sol",
        usable_window_tokens=256_000, output_limit_tokens=32_768,
        counting="input_tokens", credential_modes=("api_key", "chatgpt_plan"),
        reasoning_efforts=("low", "medium", "high", "xhigh", "max"), default_effort="medium",
        harness_configuration={"context": _context_policy(256_000),
                               "plan": {"enabled": True}}),
    "claude-haiku-5-5": ModelProfile(
        id="claude-haiku-5-5", provider="anthropic", api="messages", model="claude-haiku-5-5",
        usable_window_tokens=96_000, output_limit_tokens=32_768,
        counting="count_tokens", credential_modes=("api_key",),
        reasoning_efforts=("low", "medium", "high"), default_effort="medium",
        harness_configuration={"context": _context_policy(96_000),
                               "plan": {"enabled": True}}),
}

_CONTEXT_MARKERS = ("context_length", "context window", "maximum context", "too many tokens",
                    "prompt is too long", "input is too long")
_USAGE_MARKERS = ("usage_limit", "usage limit", "insufficient_quota", "plan_limit",
                  "rate_limit", "rate limit", "too many requests", "quota")


_PROFILE_OVERRIDES: contextvars.ContextVar[Optional[dict[str, ModelProfile]]] = (
    contextvars.ContextVar("maxcode_profile_overrides", default=None)
)


def profile(model_id):
    overrides = _PROFILE_OVERRIDES.get()
    if overrides and model_id in overrides:
        return overrides[model_id]
    try:
        return PROFILES[model_id]
    except KeyError:
        raise NotFound("Unknown model profile: %s" % model_id)


@contextlib.contextmanager
def profile_override(model_id, *, plan_enabled=None, usable_window_tokens=None):
    """Temporarily override evaluation-scoped harness settings in this context.

    Production profiles stay immutable. Only tightening `usable_window_tokens`
    (never exceeding the profile's pinned repricing cap) and toggling
    `plan.enabled` are permitted so S0–S3 evaluation runs exercise the real
    session and admission paths without altering persisted schemas.
    """
    try:
        base = PROFILES[model_id]
    except KeyError:
        raise NotFound("Unknown model profile: %s" % model_id)
    if plan_enabled is not None and type(plan_enabled) is not bool:
        raise InvalidSnapshot("plan_enabled override must be a boolean")
    if usable_window_tokens is not None and (
            type(usable_window_tokens) is not int
            or not 1 <= usable_window_tokens <= base["usable_window_tokens"]):
        raise InvalidSnapshot(
            "usable_window_tokens override must be an integer from 1 to %d"
            % base["usable_window_tokens"])
    cloned = ModelProfile(**base)
    harness_config = dict(base.get("harness_configuration") or {})
    if "context" in harness_config:
        harness_config["context"] = dict(harness_config["context"])
    if "plan" in harness_config:
        harness_config["plan"] = dict(harness_config["plan"])
    if plan_enabled is not None:
        harness_config["plan"] = dict(harness_config.get("plan") or {},
                                      enabled=plan_enabled)
    if usable_window_tokens is not None:
        cloned["usable_window_tokens"] = usable_window_tokens
        if "context" in harness_config:
            harness_config["context"]["window_tokens"] = usable_window_tokens
    cloned["harness_configuration"] = harness_config
    current = dict(_PROFILE_OVERRIDES.get() or {})
    current[model_id] = cloned
    token = _PROFILE_OVERRIDES.set(current)
    try:
        yield cloned
    finally:
        _PROFILE_OVERRIDES.reset(token)


def validate_invocation(invocation):
    if type(invocation) is not dict or set(invocation) - {"instructions", "items", "tools"}:
        raise InvalidSnapshot("Invocation has unexpected fields")
    if type(invocation.get("instructions")) not in (str, type(None)):
        raise InvalidSnapshot("Invocation instructions must be text")
    for section in ("items", "tools"):
        if invocation.get(section) is not None and type(invocation[section]) is not list:
            raise InvalidSnapshot("Invocation %s must be a list" % section)
    for item in invocation.get("items") or []:
        if type(item) is not dict:
            raise InvalidSnapshot("Invocation items must be objects")
        kind = item.get("type")
        role = item.get("role")
        if kind == "opaque":
            if item.get("provider") not in ("openai", "anthropic") or "blob" not in item:
                raise InvalidSnapshot("Opaque item needs an originating provider and blob")
            continue
        if kind == "tool_result":
            if type(item.get("call_id")) is not str or type(item.get("content")) is not list:
                raise InvalidSnapshot("Tool result needs a call_id and content blocks")
            continue
        if role in ("user", "assistant") and type(item.get("content")) is list:
            for block in item["content"]:
                if type(block) is not dict:
                    raise InvalidSnapshot("Invocation content blocks must be objects")
                if block.get("type") == "opaque":
                    if block.get("provider") not in ("openai", "anthropic") or "blob" not in block:
                        raise InvalidSnapshot("Opaque block needs an originating provider and blob")
                elif block.get("type") == "tool_call":
                    if (type(block.get("id")) is not str
                            or type(block.get("name")) is not str or "input" not in block):
                        raise InvalidSnapshot("Tool call block needs id, name and input")
                elif block.get("type") != "text":
                    raise InvalidSnapshot("Unknown invocation content block")
            continue
        raise InvalidSnapshot("Unknown invocation item")
    for tool in invocation.get("tools") or []:
        if (type(tool) is not dict
                or type(tool.get("name")) is not str or type(tool.get("description")) is not str
                or type(tool.get("parameters")) is not dict):
            raise InvalidSnapshot("Tool needs name, description and a parameters object")
    return invocation


def _openai_body(profile_, invocation, mode):
    items = []
    for item in invocation.get("items") or []:
        if item.get("type") == "opaque":
            if item["provider"] != "openai":
                raise InvalidSnapshot("An Anthropic continuation cannot go to OpenAI")
            items.append(item["blob"])
        elif item.get("type") == "tool_result":
            items.append({"type": "function_call_output", "call_id": item["call_id"],
                          "output": json.dumps(item["content"], sort_keys=True)})
        else:
            # An assistant turn can carry text, tool calls and opaque
            # continuations; each function call or reasoning blob is its own
            # input item, flushing any text as a message first.
            content: list = []
            for block in item["content"]:
                kind = block.get("type")
                if kind in ("tool_call", "opaque"):
                    if content:
                        items.append({"type": "message", "role": item["role"], "content": content})
                        content = []
                    if kind == "tool_call":
                        items.append({"type": "function_call", "call_id": block["id"],
                                      "name": block["name"],
                                      "arguments": json.dumps(block["input"], sort_keys=True)})
                    else:
                        if block["provider"] != "openai":
                            raise InvalidSnapshot("An Anthropic continuation cannot go to OpenAI")
                        items.append(block["blob"])
                elif kind == "text":
                    content.append({"type": "input_text" if item["role"] == "user" else "output_text",
                                    "text": block["text"]})
                else:
                    raise InvalidSnapshot("Unsupported invocation content block")
            if content:
                items.append({"type": "message", "role": item["role"], "content": content})
    body = {"model": profile_["model"], "input": items}
    if invocation.get("instructions"):
        body["instructions"] = invocation["instructions"]
    if invocation.get("tools"):
        body["tools"] = [{"type": "function", "name": tool["name"], "description": tool["description"],
                          "parameters": tool["parameters"]} for tool in invocation["tools"]]
    return body


def _openai_call_body(profile_, invocation, mode):
    body = _openai_body(profile_, invocation, mode)
    body.update({"store": False, "stream": True,
                 "reasoning": {"effort": profile_["default_effort"]}})
    if mode == "api_key":
        body["max_output_tokens"] = profile_["output_limit_tokens"]
    # chatgpt_plan: no max_output_tokens, no temperature, store/stream pinned.
    return body


def _anthropic_body(profile_, invocation, mode):
    messages = []
    for item in invocation.get("items") or []:
        if item.get("type") == "opaque":
            raise InvalidSnapshot("A standalone Anthropic continuation has no message context")
        if item.get("type") == "tool_result":
            messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": item["call_id"],
                 "content": item["content"]}]})
        else:
            blocks = []
            for block in item["content"]:
                kind = block.get("type")
                if kind == "text":
                    blocks.append({"type": "text", "text": block["text"]})
                elif kind == "tool_call":
                    blocks.append({"type": "tool_use", "id": block["id"], "name": block["name"],
                                   "input": block["input"]})
                elif kind == "opaque":
                    if block["provider"] != "anthropic":
                        raise InvalidSnapshot("An OpenAI continuation cannot go to Anthropic")
                    blocks.append(block["blob"])
                else:
                    raise InvalidSnapshot("Unsupported invocation content block")
            messages.append({"role": item["role"], "content": blocks})
    body = {"model": profile_["model"], "max_tokens": profile_["output_limit_tokens"],
            "messages": messages}
    if invocation.get("instructions"):
        body["system"] = invocation["instructions"]
    if invocation.get("tools"):
        body["tools"] = [{"name": tool["name"], "description": tool["description"],
                          "input_schema": tool["parameters"]} for tool in invocation["tools"]]
    return body


def _headers(profile_, secret, mode):
    if profile_["provider"] == "openai":
        return {"authorization": "Bearer " + secret, "content-type": "application/json",
                "accept": "text/event-stream"}
    return {"x-api-key": secret, "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json"}


def _classify_error(status, payload):
    text = json.dumps(payload).lower() if payload else ""
    if status in (401, 403):
        return "authentication"
    if status == 404:
        return "model_unavailable"
    if status == 429 or any(marker in text for marker in _USAGE_MARKERS):
        return "usage_limit"
    if status == 400 and any(marker in text for marker in _CONTEXT_MARKERS):
        return "context_window"
    return "provider_unavailable" if status and status >= 500 else "provider_error"


def _raise_http(status, body):
    try:
        payload = json.loads(body or b"")
    except ValueError:
        payload = None
    detail = ""
    if type(payload) is dict:
        detail = str(payload.get("error", {}).get("message") or payload.get("error", {}).get("type") or "")
    raise ProviderError("Provider request failed (%s%s)" % (status, ": " + detail[:160] if detail else ""),
                        reason=_classify_error(status, payload), status=status)


def _post(url, headers, body, timeout=REQUEST_TIMEOUT_SECONDS):
    request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                     headers=headers, method="POST")
    try:
        return urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        _raise_http(exc.code, exc.read())
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProviderError("The provider did not answer", reason="provider_unavailable") from exc


def _iter_sse(response):
    """Yield decoded JSON events from a text/event-stream body."""
    for raw in response:
        line = raw.decode("utf-8", "replace").strip()
        if line.startswith("data:"):
            data = line[5:].strip()
            if data and data != "[DONE]":
                try:
                    yield json.loads(data)
                except ValueError:
                    raise ProviderError("The provider sent a malformed event")


def _openai_result(profile_, response):
    final = None
    for event in _iter_sse(response):
        if event.get("type") in ("response.completed", "response.incomplete", "response.failed"):
            final = event.get("response")
    if final is None:
        raise ProviderError("The provider stream ended without a final response")
    if final.get("status") == "failed" or final.get("error"):
        detail = (final.get("error") or {}).get("message", "the request failed")
        raise ProviderError("Provider request failed: %s" % str(detail)[:160])
    if final.get("status") == "incomplete":
        reason = (final.get("incomplete_details") or {}).get("reason", "")
        if reason == "max_output_tokens":
            stop = "max_output"
        else:
            stop = "incomplete"
    else:
        stop = "end"
    blocks = []
    for item in final.get("output") or []:
        kind = item.get("type")
        if kind == "message":
            for part in item.get("content") or []:
                if part.get("type") in ("output_text", "text"):
                    blocks.append({"type": "text", "text": part.get("text", "")})
                elif part.get("type") == "refusal":
                    blocks.append({"type": "refusal", "text": part.get("refusal", "")})
        elif kind == "function_call":
            blocks.append({"type": "tool_call", "id": item.get("call_id"), "name": item.get("name"),
                           "arguments": item.get("arguments", "")})
            if stop == "end":
                stop = "tool_calls"
        elif kind in ("reasoning",):
            blocks.append({"type": "opaque", "provider": "openai", "blob": item})
        else:
            blocks.append({"type": "opaque", "provider": "openai", "blob": item})
    usage = final.get("usage") or {}
    details = usage.get("input_tokens_details") or {}
    return {"provider": "openai", "model": final.get("model", profile_["model"]),
            "request_id": final.get("id"), "stop_reason": stop, "blocks": blocks,
            "usage": {"input_tokens": usage.get("input_tokens"),
                      "cached_input_tokens": details.get("cached_tokens", 0),
                      "output_tokens": usage.get("output_tokens")}}


def _anthropic_result(profile_, response):
    try:
        payload = json.loads(response.read())
    except ValueError as exc:
        raise ProviderError("The provider sent an unreadable response") from exc
    if payload.get("type") == "error":
        raise ProviderError("Provider request failed: %s" % str(payload.get("error", ""))[:160])
    blocks = []
    for part in payload.get("content") or []:
        kind = part.get("type")
        if kind == "text":
            blocks.append({"type": "text", "text": part.get("text", "")})
        elif kind == "tool_use":
            blocks.append({"type": "tool_call", "id": part.get("id"), "name": part.get("name"),
                           "arguments": json.dumps(part.get("input"), sort_keys=True)})
        else:
            # thinking/redacted_thinking and future parts stay provider-scoped.
            blocks.append({"type": "opaque", "provider": "anthropic", "blob": part})
    usage = payload.get("usage") or {}
    stop = {"end_turn": "end", "stop_sequence": "end", "tool_use": "tool_calls",
            "max_tokens": "max_output", "refusal": "refusal"}.get(payload.get("stop_reason"), "end")
    return {"provider": "anthropic", "model": payload.get("model", profile_["model"]),
            "request_id": payload.get("id"), "stop_reason": stop, "blocks": blocks,
            "usage": {"input_tokens": usage.get("input_tokens"),
                      "cached_input_tokens": usage.get("cache_read_input_tokens", 0),
                      "cache_write_tokens": usage.get("cache_creation_input_tokens", 0),
                      "output_tokens": usage.get("output_tokens")}}


def _resolve(model_id, credential_id, mode, root):
    profile_ = profile(model_id)
    meta = describe(credential_id, root=root)
    mode = mode or meta["mode"]
    if meta["provider"] != profile_["provider"]:
        raise InvalidSnapshot("Credential %s is for %s, not %s"
                              % (credential_id, meta["provider"], profile_["provider"]))
    if mode not in profile_["credential_modes"]:
        raise InvalidSnapshot("Credential mode %s is not allowed for %s" % (mode, model_id))
    secret = _credential_secret(credential_id, mode, root)
    return profile_, mode, secret


def _credential_secret(credential_id, mode, root):
    """The bearer value for this profile: API key or fresh plan access token."""
    if mode == "chatgpt_plan":
        from .chatgpt_auth import fresh_access_token
        secret = fresh_access_token(credential_id, root=root)
    else:
        secret = read_secret(credential_id, root=root).get("secret")
    if type(secret) is not str or not secret:
        raise CredentialUnavailable("The stored credential has no secret")
    return secret


def complete(model_id, invocation, credential_id, *, mode=None, base_url=None, root=None):
    """Dispatch one canonical invocation to the provider; returns the result.

    The credential is read at dispatch and held only in memory. `mode` is the
    credential profile's mode (api_key today; chatgpt_plan when login lands).
    """
    validate_invocation(invocation)
    profile_, mode, secret = _resolve(model_id, credential_id, mode, root)
    if profile_["api"] == "responses":
        body = _openai_call_body(profile_, invocation, mode)
        url = (base_url or OPENAI_BASE_URL) + "/v1/responses"
        with _post(url, _headers(profile_, secret, mode), body) as response:
            result = _openai_result(profile_, response)
    else:
        body = _anthropic_body(profile_, invocation, mode)
        url = (base_url or ANTHROPIC_BASE_URL) + "/v1/messages"
        with _post(url, _headers(profile_, secret, mode), body) as response:
            result = _anthropic_result(profile_, response)
    result["model_profile"] = model_id
    result["credential_mode"] = mode
    return result


def count_tokens(model_id, invocation, credential_id, *, mode=None, base_url=None, root=None):
    """Count the rendered request with the profile's counting endpoint."""
    validate_invocation(invocation)
    profile_, mode, secret = _resolve(model_id, credential_id, mode, root)
    if profile_["api"] == "responses":
        body = _openai_body(profile_, invocation, mode)
        url = (base_url or OPENAI_BASE_URL) + "/v1/responses/input_tokens"
    else:
        body = _anthropic_body(profile_, invocation, mode)
        url = (base_url or ANTHROPIC_BASE_URL) + "/v1/messages/count_tokens"
    with _post(url, _headers(profile_, secret, mode), body) as response:
        try:
            payload = json.loads(response.read())
        except ValueError as exc:
            raise ProviderError("The provider sent an unreadable count") from exc
    count = payload.get("input_tokens")
    if type(count) is not int:
        raise ProviderError("The provider count has no input_tokens")
    return count


def _get(url, headers, timeout=REQUEST_TIMEOUT_SECONDS):
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        return urllib.request.urlopen(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        _raise_http(exc.code, exc.read())
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProviderError("The provider did not answer", reason="provider_unavailable") from exc


def probe(credential_id, *, base_url=None, root=None):
    """Reachability check: list the credential provider's model catalog.

    Uses the network; not billed. Returns provider, reachability and the
    catalog's model IDs — never the key.
    """
    meta = describe(credential_id, root=root)
    provider = meta["provider"]
    secret = _credential_secret(credential_id, meta["mode"], root)
    base = base_url or (OPENAI_BASE_URL if provider == "openai" else ANTHROPIC_BASE_URL)
    headers = {"authorization": "Bearer " + secret} if provider == "openai" else {
        "x-api-key": secret, "anthropic-version": ANTHROPIC_VERSION}
    with _get(base + "/v1/models", headers) as response:
        try:
            payload = json.loads(response.read())
        except ValueError as exc:
            raise ProviderError("The provider sent an unreadable catalog") from exc
    if provider == "openai" and meta["mode"] == "chatgpt_plan":
        # The plan catalog has its own wire shape and server ordering.
        models = list(dict.fromkeys(entry["slug"] for entry in payload.get("models", [])
                                    if entry.get("visibility") == "list" and
                                    type(entry.get("slug")) is str and entry["slug"]))
    else:
        models = sorted(entry.get("id") for entry in payload.get("data", []) if entry.get("id"))
    return {"credential_profile": credential_id, "provider": provider, "reachable": True,
            "models": models, "error": None}

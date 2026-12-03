"""
This module handles the querying of LLMs through the OpenRouter API.
"""

import json
import math
import os
import re
import time
from dataclasses import dataclass, field

import requests

from lasv import prompts
from lasv import colors


# HTTP statuses that retrying cannot fix (bad request, auth, credit,
# forbidden, unknown model)
NON_RETRYABLE = {400, 401, 402, 403, 404}
REQUEST_TIMEOUT = 300  # seconds; reasoning models can be slow
OPENROUTER_BASE = "https://openrouter.ai/api/v1"
# Context window assumed for models without context_tokens in
# config.yaml (set it for every study model)
DEFAULT_CONTEXT_TOKENS = 131_072
# Room kept for the reply, reasoning included, when max_tokens is unset
REPLY_RESERVE_TOKENS = 16_384
# Characters per token assumed when sizing a request. Measured on the
# vetting run (gpt-oss-120b, structured prompt): 2.56-3.30, so 2.5 errs
# on the large side; a provider that still finds a request too long is
# caught as ContextTooLong
CHARS_PER_TOKEN = 2.5
# How providers word a request over the context window (HTTP 400)
CONTEXT_ERROR = re.compile(
    r"context.{0,20}(length|window|size)|too many (input )?tokens|"
    r"maximum.{0,30}tokens|prompt is too long", re.IGNORECASE)


@dataclass(frozen=True)
class Endpoint:
    """
    Where a model is served: OpenRouter by default, or any other
    OpenAI-compatible server (e.g. LM Studio on localhost:1234/v1).
    """
    api_base: str = OPENROUTER_BASE
    api_key_env: str | None = "OPENROUTER_API_KEY"
    # Extra request fields, e.g. {"reasoning": {"effort": "low"},
    # "max_tokens": 8192, "temperature": 0, "seed": 1}
    params: dict = field(default_factory=dict)
    # Context window of the model, in tokens
    context_tokens: int = DEFAULT_CONTEXT_TOKENS

    def input_budget(self) -> int:
        """Tokens a request may use, leaving room for the reply."""
        reply = int(self.params.get("max_tokens") or REPLY_RESERVE_TOKENS)
        return self.context_tokens - reply

    def api_key(self) -> str | None:
        """The API key from the environment, if one is needed."""
        return os.environ.get(self.api_key_env) if self.api_key_env \
            else None

    def is_openrouter(self) -> bool:
        """True when requests go to OpenRouter, which reports costs."""
        return self.api_base.rstrip("/") == OPENROUTER_BASE


class LlmError(Exception):
    """A model query failed for good (after any retries)."""


class ContextTooLong(LlmError):
    """The provider rejected the request as longer than the model's
    context window."""


@dataclass(frozen=True)
class LlmUsage:
    """Usage and provenance details for a single request."""
    spec_chars: int
    system_chars: int
    cost: float | None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    cached_tokens: int | None = None
    latency_s: float | None = None
    finish_reason: str | None = None
    model: str | None = None       # model that actually answered
    params: dict = field(default_factory=dict)  # request fields as sent

    @property
    def truncated(self) -> bool:
        """True when the reply was cut by the token limit."""
        return self.finish_reason == "length"


def _usage_from(result: dict, choice: dict, endpoint: Endpoint,
                base: LlmUsage) -> LlmUsage:
    """Fill token counts, cost and finish reason from a reply."""
    usage = result.get("usage") or {}
    if not isinstance(usage, dict):
        usage = {}
    completion = usage.get("completion_tokens_details") or {}
    prompt = usage.get("prompt_tokens_details") or {}
    cost = usage.get("total_cost", usage.get("cost"))
    if cost is None and not endpoint.is_openrouter():
        cost = 0.0
    return LlmUsage(
        spec_chars=base.spec_chars, system_chars=base.system_chars,
        cost=cost,
        prompt_tokens=usage.get("prompt_tokens"),
        completion_tokens=usage.get("completion_tokens"),
        reasoning_tokens=completion.get("reasoning_tokens"),
        cached_tokens=prompt.get("cached_tokens"),
        latency_s=base.latency_s,
        finish_reason=choice.get("finish_reason"),
        model=result.get("model"),
        params=base.params)


def _backoff(retry_count: int, base_delay: int = 1,
             max_delay: int = 60) -> int:
    """Exponential backoff delay in seconds for a given retry number."""
    return min(base_delay * (2 ** retry_count), max_delay)


def user_content(spec1_content: str, spec2_content: str) -> str:
    """The user message of a comparison request."""
    return f"OLD:\n{spec1_content}\n\nNEW:\n{spec2_content}"


def estimate_tokens(prompt_name: str, spec1_content: str,
                    spec2_content: str) -> int:
    """Upper estimate of the input tokens of a comparison request."""
    chars = len(prompts.INSTRUCTIONS[prompt_name]) + len(
        user_content(spec1_content, spec2_content))
    return math.ceil(chars / CHARS_PER_TOKEN)


def query_model(
    model: str, spec1_content: str, spec2_content: str,
    prompt_name: str, endpoint: Endpoint = Endpoint(),
) -> tuple[str, LlmUsage]:
    """
    Query a model through an OpenAI-compatible endpoint (OpenRouter by
    default) to compare two specs. Retries transient failures with
    exponential backoff; raises LlmError when the query cannot succeed.
    Returns the reply text and usage (cost 0 for non-OpenRouter
    endpoints that report none, e.g. local servers).
    """
    api_key = endpoint.api_key()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    prompt = prompts.INSTRUCTIONS[prompt_name]
    sent_system_chars = len(prompt)
    sent_spec_chars = len(spec1_content) + len(spec2_content)

    sent_params = dict(endpoint.params)
    structured = prompt_name in prompts.JSON_PROMPTS
    if structured:
        sent_params.setdefault("response_format", {
            "type": "json_schema",
            "json_schema": {"name": "spec_changes", "strict": True,
                            "schema": prompts.reply_schema()}})
    if endpoint.is_openrouter():
        sent_params.setdefault("usage", {"include": True})
        provider = dict(sent_params.get("provider") or {})
        # Zero-data-retention endpoints only, whatever the account says
        provider.setdefault("zdr", True)
        if structured:
            # Only route to providers that enforce the schema
            provider.setdefault("require_parameters", True)
        sent_params["provider"] = provider
    body = {"model": model,
            "messages": [{"role": "system", "content": prompt},
                         {"role": "user", "content": user_content(
                             spec1_content, spec2_content)}],
            **sent_params}

    max_retries = 6
    for retry_count in range(max_retries + 1):
        started = time.monotonic()
        last = retry_count == max_retries
        try:
            response = requests.post(
                url=f"{endpoint.api_base.rstrip('/')}/chat/completions",
                headers=headers,
                data=json.dumps(body),
                timeout=REQUEST_TIMEOUT
            )
        except requests.exceptions.RequestException as e:
            if last:
                raise LlmError(f"Network error after retries: {e}") from e
            delay = _backoff(retry_count)
            print(colors.yellow(f"Network error: {e}. Retrying in {delay} "
                                f"s ({retry_count + 1}/{max_retries})"))
            time.sleep(delay)
            continue

        if response.status_code != 200:
            status = response.status_code
            if status == 400 and CONTEXT_ERROR.search(response.text):
                raise ContextTooLong(f"HTTP 400 from {endpoint.api_base}: "
                                     f"{response.text[:300]}")
            if status in NON_RETRYABLE or last:
                raise LlmError(f"HTTP {status} from {endpoint.api_base}: "
                               f"{response.text[:300]}")
            delay = _backoff(retry_count)
            print(colors.yellow(f"HTTP {status} from OpenRouter. Retrying "
                                f"in {delay} s "
                                f"({retry_count + 1}/{max_retries})"))
            time.sleep(delay)
            continue

        try:
            result = response.json()
        except json.JSONDecodeError as e:
            raise LlmError("Invalid JSON from OpenRouter: "
                           f"{response.text[:300]}") from e

        choices = result.get("choices") if isinstance(result, dict) else None
        if choices:
            # No content (e.g. a reasoning model that spent its token
            # limit, or a filtered reply): an empty reply, judged by the
            # caller on its finish reason, not an error that would undo
            # the whole release's diagnosis
            content = choices[0].get("message", {}).get("content") or ""
            return content, _usage_from(
                result, choices[0], endpoint,
                LlmUsage(spec_chars=sent_spec_chars,
                         system_chars=sent_system_chars, cost=None,
                         latency_s=round(time.monotonic() - started, 2),
                         params=sent_params))

        error = result.get("error") if isinstance(result, dict) else None
        if last:
            raise LlmError(f"Unexpected reply from OpenRouter: {error}")
        delay = _backoff(retry_count)
        print(colors.yellow(f"Unexpected reply from OpenRouter ({error}). "
                            f"Retrying in {delay} s "
                            f"({retry_count + 1}/{max_retries})"))
        time.sleep(delay)

    raise LlmError("Unexpected exit from retry loop")

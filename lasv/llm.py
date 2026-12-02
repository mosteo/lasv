"""
This module handles the querying of LLMs through the OpenRouter API.
"""

import os
import json
import time
from dataclasses import dataclass

import requests

from lasv import prompts
from lasv import colors


# HTTP statuses that retrying cannot fix (bad request, auth, credit,
# forbidden, unknown model)
NON_RETRYABLE = {400, 401, 402, 403, 404}
REQUEST_TIMEOUT = 300  # seconds; reasoning models can be slow
OPENROUTER_BASE = "https://openrouter.ai/api/v1"


@dataclass(frozen=True)
class Endpoint:
    """
    Where a model is served: OpenRouter by default, or any other
    OpenAI-compatible server (e.g. LM Studio on localhost:1234/v1).
    """
    api_base: str = OPENROUTER_BASE
    api_key_env: str | None = "OPENROUTER_API_KEY"

    def api_key(self) -> str | None:
        """The API key from the environment, if one is needed."""
        return os.environ.get(self.api_key_env) if self.api_key_env \
            else None

    def is_openrouter(self) -> bool:
        """True when requests go to OpenRouter, which reports costs."""
        return self.api_base.rstrip("/") == OPENROUTER_BASE


class LlmError(Exception):
    """A model query failed for good (after any retries)."""


@dataclass(frozen=True)
class LlmUsage:
    """LLM usage details for a single request."""
    spec_chars: int
    system_chars: int
    cost: float | None


def _backoff(retry_count: int, base_delay: int = 1,
             max_delay: int = 60) -> int:
    """Exponential backoff delay in seconds for a given retry number."""
    return min(base_delay * (2 ** retry_count), max_delay)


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
    user_content = f"OLD:\n{spec1_content}\n\nNEW:\n{spec2_content}"
    sent_system_chars = len(prompt)
    sent_spec_chars = len(spec1_content) + len(spec2_content)

    max_retries = 6
    for retry_count in range(max_retries + 1):
        last = retry_count == max_retries
        try:
            response = requests.post(
                url=f"{endpoint.api_base.rstrip('/')}/chat/completions",
                headers=headers,
                data=json.dumps({
                    "model": model,
                    "messages": [
                        {"role": "system", "content": prompt},
                        {"role": "user", "content": user_content}
                    ]
                }),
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
            content = choices[0].get("message", {}).get("content")
            if content is None:
                raise LlmError("Empty reply (finish_reason: "
                               f"{choices[0].get('finish_reason')})")
            usage = result.get("usage", {})
            total_cost = None
            if isinstance(usage, dict):
                total_cost = usage.get("total_cost", usage.get("cost"))
            if total_cost is None and not endpoint.is_openrouter():
                total_cost = 0.0
            return content, LlmUsage(spec_chars=sent_spec_chars,
                                     system_chars=sent_system_chars,
                                     cost=total_cost)

        error = result.get("error") if isinstance(result, dict) else None
        if last:
            raise LlmError(f"Unexpected reply from OpenRouter: {error}")
        delay = _backoff(retry_count)
        print(colors.yellow(f"Unexpected reply from OpenRouter ({error}). "
                            f"Retrying in {delay} s "
                            f"({retry_count + 1}/{max_retries})"))
        time.sleep(delay)

    raise LlmError("Unexpected exit from retry loop")

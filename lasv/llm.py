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
    prompt_name: str,
) -> tuple[str, LlmUsage]:
    """
    Query a model through the OpenRouter API to compare two specs.
    Retries transient failures with exponential backoff; raises LlmError
    when the query cannot succeed. Returns the reply text and usage.
    """
    api_key = os.environ.get("OPENROUTER_API_KEY")
    prompt = prompts.INSTRUCTIONS[prompt_name]
    user_content = f"OLD:\n{spec1_content}\n\nNEW:\n{spec2_content}"
    sent_system_chars = len(prompt)
    sent_spec_chars = len(spec1_content) + len(spec2_content)

    max_retries = 6
    for retry_count in range(max_retries + 1):
        last = retry_count == max_retries
        try:
            response = requests.post(
                url="https://openrouter.ai/api/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json"
                },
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
                raise LlmError(f"HTTP {status} from OpenRouter: "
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

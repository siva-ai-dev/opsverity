"""A small client for any provider with an OpenAI-style API. Groq is the default."""

import json
import re
import time
from collections.abc import Mapping

import httpx

GROQ_URL, GROQ_MODEL = "https://api.groq.com/openai/v1", "openai/gpt-oss-20b"
LONGEST_WAIT = 65  # the free plan has a limit per minute


class LLMError(Exception):
    """The message is safe to show: it never contains the prompt or the key."""


class LLM:
    def __init__(
        self, key: str, url: str = GROQ_URL, model: str = GROQ_MODEL, transport=None, sleep=time.sleep
    ):
        self.model, self.sleep = model, sleep
        self.http = httpx.Client(
            base_url=url, headers={"Authorization": f"Bearer {key}"}, timeout=60, transport=transport
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "LLM | None":
        key = env.get("OPSVERITY_LLM_KEY") or env.get("GROQ_API_KEY")
        if not key:
            return None
        return cls(
            key, env.get("OPSVERITY_LLM_URL") or GROQ_URL, env.get("OPSVERITY_LLM_MODEL") or GROQ_MODEL
        )

    def ask(self, name: str, system: str, user: str, schema: dict) -> tuple[dict, int]:
        """Return an answer that follows the JSON schema, and the number of tokens used."""
        body = {
            "model": self.model,
            "temperature": 0,
            "max_completion_tokens": 2000,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": name, "strict": True, "schema": schema},
            },
        }
        if "gpt-oss" in self.model:
            body["reasoning_effort"] = "low"
        problem = "no answer"
        for attempt in range(2):
            try:
                r = self.http.post("/chat/completions", json=body)
            except httpx.HTTPError as e:
                problem = type(e).__name__
                continue
            if r.is_success:
                try:
                    data = r.json()
                    return json.loads(data["choices"][0]["message"]["content"]), data["usage"]["total_tokens"]
                except (ValueError, KeyError, IndexError, TypeError):
                    problem = "the answer was not valid JSON"
                    continue
            problem = {401: "the API key was refused", 429: "the usage limit was reached"}.get(
                r.status_code, f"status {r.status_code}"
            )
            if r.status_code == 429:
                wait = r.headers.get("retry-after", "")
                if attempt or not re.fullmatch(r"[0-9.]+", wait) or float(wait) > LONGEST_WAIT:
                    break
                self.sleep(float(wait) + 1)
            elif r.status_code in (401, 403, 404, 413):
                break
        raise LLMError(problem)

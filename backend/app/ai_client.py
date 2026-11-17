"""The AI model behind Immediate Generation's "Separate forms with AI" and
translation (ollama_split.py, ollama_translate.py). One call, chat_json(),
two places to send it:

- AI_PROVIDER=openrouter (the default, locally and in the cloud): Gemma 4 on
  OpenRouter, with OPENROUTER_API_KEY (a secret) and OPENROUTER_MODEL. Only
  free models are allowed - the model id must end in ":free", no other model
  is ever tried, and every request asks OpenRouter for a price of 0 - so
  nothing can be charged.
- AI_PROVIDER=ollama (optional): a local Ollama server, OLLAMA_URL /
  OLLAMA_MODEL.

OpenRouter's free models allow about 20 requests a minute and 50 a day per
account, so requests are counted here (AI_MAX_REQUESTS_PER_MINUTE /
AI_MAX_REQUESTS_PER_DAY) and refused with a clear message before the
account's limit is hit. Counts are kept in memory: run one app process.
"""

import json
import re
import threading
import time
from collections import deque
from typing import Optional

import requests

from . import config  # noqa: F401 - loads backend/.env before the settings below are read

AI_PROVIDER = config.env("AI_PROVIDER", "openrouter").strip().lower()
_OPENROUTER = AI_PROVIDER != "ollama"

OLLAMA_URL = config.env("OLLAMA_URL", "http://localhost:11434").rstrip("/")
OLLAMA_MODEL = config.env("OLLAMA_MODEL", "gemma3")

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_API_KEY = config.env("OPENROUTER_API_KEY", "").strip()
# Gemma 3 is no longer free on OpenRouter; Gemma 4 is (see DEPLOYMENT.md).
OPENROUTER_MODEL = config.env("OPENROUTER_MODEL", "google/gemma-4-26b-a4b-it:free").strip()
APP_PUBLIC_URL = config.env("APP_PUBLIC_URL", "").strip()

_TIMEOUT_SECONDS = float(config.env("AI_TIMEOUT_SECONDS", "90" if _OPENROUTER else "300"))
_PER_MINUTE = int(config.env("AI_MAX_REQUESTS_PER_MINUTE", "15" if _OPENROUTER else "0"))
_PER_DAY = int(config.env("AI_MAX_REQUESTS_PER_DAY", "45" if _OPENROUTER else "0"))


class AIError(Exception):
    """The model can't be reached or used, or its answer was unusable; the
    message is safe to show."""


class AIRateLimited(AIError):
    """Too many AI requests right now - try again later."""


def model_name() -> str:
    return OPENROUTER_MODEL if _OPENROUTER else OLLAMA_MODEL


def describe() -> dict:
    """For /health/ready - never includes the key."""
    return {
        "provider": "openrouter" if _OPENROUTER else "ollama",
        "model": model_name(),
        "configured": bool(OPENROUTER_API_KEY) if _OPENROUTER else True,
    }


# ---- request budget -------------------------------------------------------------


class Window:
    """At most `limit` events per `seconds` (0 = unlimited)."""

    def __init__(self, limit: int, seconds: float):
        self.limit, self.seconds = limit, seconds
        self.events = deque()
        self.lock = threading.Lock()

    def take(self) -> Optional[float]:
        """Counts one event; returns None, or the seconds to wait if full."""
        if self.limit <= 0:
            return None
        with self.lock:
            now = time.monotonic()
            while self.events and self.events[0] <= now - self.seconds:
                self.events.popleft()
            if len(self.events) >= self.limit:
                return self.events[0] + self.seconds - now
            self.events.append(now)
            return None


_minute = Window(_PER_MINUTE, 60)
_day = Window(_PER_DAY, 24 * 3600)


def _take_budget() -> None:
    wait = _minute.take()
    if wait is not None:
        raise AIRateLimited(f"The AI is busy - too many requests this minute. Try again in {int(wait) + 1} seconds.")
    wait = _day.take()
    if wait is not None:
        hours = max(1, round(wait / 3600))
        raise AIRateLimited(f"Today's free AI requests are used up. Try again in about {hours} hour{'s' if hours != 1 else ''}.")


# ---- the two providers ---------------------------------------------------------------


def _json_from(text: str) -> dict:
    """The JSON object in a model's answer, even wrapped in ```json fences."""
    text = (text or "").strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("no JSON object")
    return json.loads(text[start:end + 1])


def _ollama(system: str, user: str, schema: dict, num_ctx: int) -> dict:
    try:
        response = requests.post(
            f"{OLLAMA_URL}/api/chat",
            json={
                "model": OLLAMA_MODEL,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "format": schema,
                "stream": False,
                "options": {"temperature": 0, "num_ctx": num_ctx},
            },
            timeout=_TIMEOUT_SECONDS,
        )
    except requests.ConnectionError as error:
        raise AIError(f"Can't reach Ollama at {OLLAMA_URL} - start it (run \"ollama serve\") and try again.") from error
    except requests.Timeout as error:
        raise AIError(f"{OLLAMA_MODEL} took longer than {_TIMEOUT_SECONDS:g}s to answer - try again.") from error
    if response.status_code == 404:
        raise AIError(f'The model "{OLLAMA_MODEL}" isn\'t installed - run "ollama pull {OLLAMA_MODEL}".')
    if response.status_code != 200:
        raise AIError(f"Ollama returned HTTP {response.status_code}: {response.text[:300]}")
    try:
        return json.loads(response.json()["message"]["content"])
    except (KeyError, TypeError, ValueError) as error:
        raise AIError(f"{OLLAMA_MODEL} didn't answer with usable JSON - try again.") from error


def _openrouter(system: str, user: str, schema: dict) -> dict:
    if not OPENROUTER_MODEL.endswith(":free"):
        raise AIError(f'OPENROUTER_MODEL must be a free model (ending in ":free"), not "{OPENROUTER_MODEL}".')
    if not OPENROUTER_API_KEY:
        raise AIError("The AI isn't set up - OPENROUTER_API_KEY is missing.")
    headers = {"Authorization": f"Bearer {OPENROUTER_API_KEY}", "X-Title": "Amel Survey Toolkit"}
    if APP_PUBLIC_URL:
        headers["HTTP-Referer"] = APP_PUBLIC_URL
    # Instructions go in the user message: some free providers don't take
    # a system message.
    prompt = f"{system}\n\n{user}\n\nAnswer with one JSON object that follows this JSON Schema:\n{json.dumps(schema)}"
    try:
        response = requests.post(
            OPENROUTER_URL,
            headers=headers,
            json={
                "model": OPENROUTER_MODEL,  # this model only - no "models" fallback list
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0,
                "max_tokens": 4096,
                "response_format": {"type": "json_object"},
                "provider": {"max_price": {"prompt": 0, "completion": 0}},
            },
            timeout=_TIMEOUT_SECONDS,
        )
    except requests.ConnectionError as error:
        raise AIError("Can't reach OpenRouter - check the internet connection and try again.") from error
    except requests.Timeout as error:
        raise AIError(f"The AI took longer than {_TIMEOUT_SECONDS:g}s to answer - try again.") from error
    if response.status_code in (401, 403):
        raise AIError("OpenRouter refused the API key - check OPENROUTER_API_KEY.")
    if response.status_code == 402:
        raise AIError("OpenRouter asked for credits. This app only uses free models, so nothing was charged - try again later.")
    if response.status_code == 404:
        raise AIError(f'OpenRouter has no free model "{OPENROUTER_MODEL}" right now - pick another ":free" model.')
    if response.status_code == 429:
        raise AIRateLimited("The free AI limit was reached on OpenRouter - try again in a few minutes.")
    if response.status_code != 200:
        raise AIError(f"OpenRouter returned HTTP {response.status_code} - try again.")
    try:
        body = response.json()
        if body.get("error"):
            raise AIError(f"OpenRouter: {str(body['error'].get('message') or 'error')[:200]} - try again.")
        return _json_from(body["choices"][0]["message"]["content"])
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise AIError(f"{OPENROUTER_MODEL} didn't answer with usable JSON - try again.") from error


def chat_json(system: str, user: str, schema: dict, num_ctx: int = 8192) -> dict:
    """Asks the model and returns its JSON answer (a dict). Raises
    AIRateLimited when the request budget is used up, AIError otherwise."""
    _take_budget()
    if _OPENROUTER:
        return _openrouter(system, user, schema)
    return _ollama(system, user, schema, num_ctx)

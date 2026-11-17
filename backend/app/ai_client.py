"""The AI model behind Immediate Generation's "Separate forms with AI" and
translation (ollama_split.py, ollama_translate.py). One call, chat_json(),
two places to send it:

- AI_PROVIDER=openrouter (the default, locally and in the cloud): Gemma 4 on
  OpenRouter, with OPENROUTER_API_KEY (a secret) and OPENROUTER_MODEL. Only
  free models are allowed - the model, and every model in
  OPENROUTER_FALLBACK_MODELS (asked when it is busy or its answer is
  unusable), must end in ":free",
  and every request asks OpenRouter for a price of 0 - so nothing can be
  charged.
- AI_PROVIDER=ollama (optional): a local Ollama server, OLLAMA_URL /
  OLLAMA_MODEL.

OpenRouter's free models allow about 20 requests a minute and 50 a day per
account, so requests are counted here (AI_MAX_REQUESTS_PER_MINUTE /
AI_MAX_REQUESTS_PER_DAY) and refused with a clear message before the
account's limit is hit. Counts are kept in memory: run one app process.
"""

import json
import os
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

OPENROUTER_BASE_URL = config.env("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").strip().rstrip("/")
OPENROUTER_URL = OPENROUTER_BASE_URL + "/chat/completions"
OPENROUTER_API_KEY = config.env("OPENROUTER_API_KEY", "").strip()
# Gemma 3 is no longer free on OpenRouter; Gemma 4 is (see DEPLOYMENT.md).
OPENROUTER_MODEL = config.env("OPENROUTER_MODEL", "google/gemma-4-26b-a4b-it:free").strip()
# Free models asked, in order, when OPENROUTER_MODEL is busy or unavailable.
# Each must end in ":free" too. Set it empty to use OPENROUTER_MODEL only.
_DEFAULT_FALLBACKS = "google/gemma-4-31b-it:free,nvidia/nemotron-3.5-super-vl:free,baidu/ernie-5.5-flash-preview:free"
# os.environ, not config.env(): an empty value here means "no fallbacks", not "use the default".
OPENROUTER_FALLBACK_MODELS = [m.strip() for m in os.environ.get("OPENROUTER_FALLBACK_MODELS", _DEFAULT_FALLBACKS).split(",")
                              if m.strip()]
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
        **({"fallback_models": OPENROUTER_FALLBACK_MODELS} if _OPENROUTER else {}),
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


_THINK_BLOCK = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.S | re.I)
_THINK_END = re.compile(r"</think(?:ing)?>", re.I)
_THINK_START = re.compile(r"<think(?:ing)?>", re.I)
_FENCED = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)
_DECODER = json.JSONDecoder()


def _without_thinking(text: str) -> str:
    """The answer without a reasoning model's <think>...</think> notes,
    which can hold braces - even JSON - of their own."""
    text = _THINK_BLOCK.sub("", text)
    ends = list(_THINK_END.finditer(text))
    if ends:  # notes whose opening tag came from the model's prompt template
        text = text[ends[-1].end():]
    start = _THINK_START.search(text)
    if start:  # notes cut off before they ended: no answer after them
        text = text[:start.start()]
    return text.strip()


def _closing_brace(text: str, start: int) -> int:
    """Where the {...} opened at `start` closes (braces inside JSON strings
    don't count), or -1 when it never does - the answer was cut off."""
    depth, in_string, escaped = 0, False, False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index
    return -1


def _json_from(text) -> dict:
    """The JSON object in a model's answer: on its own, in ```json fences,
    after <think> notes or among prose - the first {...} that is valid JSON.
    ValueError when there's none: no text, JSON cut off, or JSON that isn't
    an object (an array, a bare value)."""
    if not isinstance(text, str):
        raise ValueError("no answer text")
    text = _without_thinking(text)
    if not text:
        raise ValueError("empty answer")
    fenced = _FENCED.search(text)
    for whole in ([fenced.group(1).strip()] if fenced else []) + [text]:
        try:
            value = json.loads(whole)
        except ValueError:
            continue
        if not isinstance(value, dict):
            raise ValueError("the answer is JSON, but not an object")
        return value
    start = text.find("{")
    while start >= 0:
        try:
            return _DECODER.raw_decode(text, start)[0]
        except ValueError:
            # Not JSON ("{number}", a template): skip it whole, so an object
            # nested in something cut off is never taken for the answer.
            end = _closing_brace(text, start)
            if end < 0:
                break
            start = text.find("{", end + 1)
    raise ValueError("no JSON object")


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


# A free model's shared pool at its upstream provider (Google AI Studio for
# Gemma 4) is often full for everyone for a while. When it is - or the model
# is withdrawn or down, or answers with nothing usable - the next model in
# OPENROUTER_FALLBACK_MODELS is asked at once. After a short wait the models
# that were busy are asked again; one that answered unusably or is withdrawn
# isn't. OpenRouter's own limits on this account (per minute / per day), a
# refused key and a request for credits end the request at once.
_RETRY_WAITS = (3, 8)
_MAX_RETRY_WAIT = 15
_MAX_REQUESTS = 6  # per chat_json() call, every model and retry included
# Models OpenRouter said can't answer with reasoning off (ERNIE 5.5 Flash):
# asked as they are from then on, so that refusal costs one request per run.
_MUST_REASON = set()


def _models() -> list:
    """The model, then its free fallbacks, without repeats."""
    models = [OPENROUTER_MODEL]
    for model in OPENROUTER_FALLBACK_MODELS:
        if model not in models:
            models.append(model)
    return models


def _error_of(response) -> dict:
    try:
        error = response.json().get("error")
    except (ValueError, AttributeError):
        return {}
    return error if isinstance(error, dict) else {}


def _busy_upstream(response) -> bool:
    """A 429 from the upstream provider's shared free pool (not this account's limit)."""
    if response.status_code != 429:
        return False
    error = _error_of(response)
    metadata = error.get("metadata") if isinstance(error.get("metadata"), dict) else {}
    return "upstream" in str(metadata.get("limit_source", "")) or "upstream" in str(metadata.get("raw", ""))


def _busy(response) -> bool:
    """Worth asking this model again after a wait: busy upstream, or down for now."""
    return _busy_upstream(response) or response.status_code in (502, 503)


def _reasoning_refused(response) -> bool:
    """A 400 saying this model can't answer with its reasoning turned off."""
    return response.status_code == 400 and "reasoning" in str(_error_of(response).get("message", "")).lower()


def _retry_wait(response, default: float) -> float:
    try:
        return min(float(response.headers.get("Retry-After", default)), _MAX_RETRY_WAIT)
    except (TypeError, ValueError):
        return default


def _short(model: str) -> str:
    return model.split("/")[-1].removesuffix(":free")


def _rate_limit_message(response, models: list) -> str:
    if _busy_upstream(response):
        names = ", ".join(_short(m) for m in models)
        return (f"The free AI servers ({names}) are busy for everyone right now - your key and limits are fine. "
                "Try again in a minute.")
    if "per-day" in str(_error_of(response).get("message", "")):
        return "Today's free OpenRouter requests are used up - try again tomorrow."
    return "Too many AI requests on OpenRouter right now - try again in a minute."


def _post(headers: dict, model: str, prompt: str, reasoning: bool = False):
    body = {
        "model": model,  # one model per request - no "models" list for OpenRouter to route on
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens": 4096,
        "response_format": {"type": "json_object"},
        "provider": {"max_price": {"prompt": 0, "completion": 0}},
    }
    if not reasoning:
        # A reasoning model (Nemotron) otherwise thinks a whole translation
        # batch through - more than max_tokens - and never writes the answer.
        # Models without reasoning ignore this; one that must reason answers
        # HTTP 400 and is asked again without it (see _MUST_REASON).
        body["reasoning"] = {"enabled": False}
    try:
        return requests.post(OPENROUTER_URL, headers=headers, json=body, timeout=_TIMEOUT_SECONDS)
    except requests.ConnectionError as error:
        raise AIError("Can't reach OpenRouter - check the internet connection and try again.") from error
    except requests.Timeout as error:
        raise AIError(f"The AI took longer than {_TIMEOUT_SECONDS:g}s to answer - try again.") from error


def _without_key(text: str) -> str:
    return text.replace(OPENROUTER_API_KEY, "***") if OPENROUTER_API_KEY else text


def _answer_of(response, model: str) -> dict:
    """The JSON object in an HTTP 200 answer. AIError (never AIRateLimited)
    when it's unusable: an error in the body, no choices, no content, or
    content without a whole JSON object (e.g. cut off at max_tokens)."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and body.get("error"):
        error = body["error"]
        message = error.get("message") if isinstance(error, dict) else error
        raise AIError(f"OpenRouter: {_without_key(str(message or 'error'))[:200]} - try again.")
    choices = body.get("choices") if isinstance(body, dict) else None
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    try:
        return _json_from(message.get("content"))
    except ValueError as error:
        cut_off = " (its answer was cut off)" if choice.get("finish_reason") == "length" else ""
        raise AIError(f"{model} didn't answer with usable JSON{cut_off} - try again.") from error


def _http_error(response, model: str, busy: list) -> AIError:
    """What to say about a non-200 answer."""
    if response.status_code in (401, 403):
        return AIError("OpenRouter refused the API key - check OPENROUTER_API_KEY.")
    if response.status_code == 402:
        return AIError("OpenRouter asked for credits. This app only uses free models, so nothing was charged - try again later.")
    if response.status_code == 429:
        return AIRateLimited(_rate_limit_message(response, busy or [model]))
    if response.status_code == 404:
        return AIError(f'OpenRouter has no free model "{model}" right now - pick another ":free" model.')
    return AIError(f"OpenRouter returned HTTP {response.status_code} - try again.")


def _openrouter(system: str, user: str, schema: dict) -> dict:
    models = _models()
    paid = [m for m in models if not m.endswith(":free")]
    if paid:
        raise AIError(f'Only free models are allowed (ending in ":free") - check OPENROUTER_MODEL / '
                      f'OPENROUTER_FALLBACK_MODELS: "{paid[0]}".')
    if not OPENROUTER_API_KEY:
        raise AIError("The AI isn't set up - OPENROUTER_API_KEY is missing.")
    headers = {"Authorization": f"Bearer {OPENROUTER_API_KEY}", "X-Title": "Amel Survey Toolkit"}
    if APP_PUBLIC_URL:
        headers["HTTP-Referer"] = APP_PUBLIC_URL
    # Instructions go in the user message: some free providers don't take
    # a system message.
    prompt = f"{system}\n\n{user}\n\nAnswer with one JSON object that follows this JSON Schema:\n{json.dumps(schema)}"

    sent = 0  # requests in this call; chat_json() counted the first one
    waits = list(_RETRY_WAITS)
    to_ask, busy = models, []  # busy: every model that was busy, for the message
    response = asked = unusable = last_busy = None

    def send(model: str):
        nonlocal sent
        if sent:
            _take_budget()  # every request counts against the app's budget
        sent += 1
        return _post(headers, model, prompt, reasoning=model in _MUST_REASON)

    while True:
        still_busy = []
        for model in to_ask:
            if sent >= _MAX_REQUESTS:
                break
            response, asked = send(model), model
            if _reasoning_refused(response):
                _MUST_REASON.add(model)
                if sent < _MAX_REQUESTS:
                    response = send(model)  # again, as it is
            if response.status_code == 200:
                try:
                    return _answer_of(response, model)
                except AIError as error:
                    unusable = error  # the next model is asked at once, and this one not again
                    continue
            unusable = None
            if _busy(response):
                still_busy.append(model)
                if model not in busy:
                    busy.append(model)
                last_busy = response
            elif response.status_code != 404:  # 404: withdrawn - the next model, and this one not again
                raise _http_error(response, model, busy)
        if not still_busy or not waits or sent >= _MAX_REQUESTS:
            break
        time.sleep(_retry_wait(last_busy, waits.pop(0)))
        to_ask = still_busy

    if unusable is not None:  # the last answer came, but wasn't usable
        raise unusable
    raise _http_error(response, asked, busy)


def chat_json(system: str, user: str, schema: dict, num_ctx: int = 8192) -> dict:
    """Asks the model and returns its JSON answer (a dict). Raises
    AIRateLimited when the request budget is used up, AIError otherwise."""
    _take_budget()
    if _OPENROUTER:
        return _openrouter(system, user, schema)
    return _ollama(system, user, schema, num_ctx)

"""Immediate Generation: translates questions with the AI model (Gemma 4
on OpenRouter, free; or a local Ollama model - see ai_client.py),
so a file in one language can become a form in the other - or in both.

Only what's missing is translated: the page sends the questions whose text
or choices aren't in the chosen language yet, and fills just those gaps.
Text that's in the file always stays as it is.

The model gets several questions at a time and has to answer with JSON. An
answer is only used when it really is in the target language and keeps the
same number of answer choices (the form pairs English and Arabic choices
by position). What didn't come back right is asked again in one smaller
request per batch - the texts on their own, then the choices one per line -
and left untranslated if it still doesn't. Requests are few on purpose: the
free cloud model allows about 50 a day.
"""

from __future__ import annotations

import json
import re
from typing import Dict, List, Optional, Tuple

from . import ai_client, config
from .ai_client import AIError, AIRateLimited

# Questions per request: bigger batches mean fewer requests (the free cloud
# limit counts requests, and its model takes long contexts easily).
_BATCH = int(config.env("AI_TRANSLATE_BATCH", "10" if ai_client.AI_PROVIDER == "ollama" else "30"))
_ARABIC_RE = re.compile(r"[؀-ۿݐ-ݿ]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_NAMES = {"en": "English", "ar": "Arabic"}

_SYSTEM_PROMPT = """You translate survey questionnaires between English and Arabic for a humanitarian
organisation in Lebanon. Translate each item into {target}.
- Translate faithfully and naturally; keep the meaning, numbers, names and units.
- Use clear Modern Standard Arabic for Arabic.
- "text" is a question or a section title; "choices" are its answer choices.
- Give exactly as many choices as you received, in the same order, each translated on its own.
- Every "text" and every choice must come back in {target}, never copied in the original language.
- Keep the item numbers. Answer with JSON only."""

_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "number": {"type": "integer"},
                    "text": {"type": "string"},
                    "choices": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["number", "text", "choices"],
            },
        }
    },
    "required": ["items"],
}


def _in_language(text: str, target: str) -> bool:
    """Arabic needs Arabic letters; English needs Latin ones and no Arabic.
    Text with neither (numbers, "-") passes either way."""
    if not text.strip():
        return False
    if target == "ar":
        return bool(_ARABIC_RE.search(text)) or not _LATIN_RE.search(text)
    return not _ARABIC_RE.search(text)


def _ask(items: List[dict], target: str) -> Dict[int, dict]:
    """{number: {"text", "choices"}} for one batch of {"text", "choices"}."""
    if not items:
        return {}
    lines = [
        json.dumps({"number": number, "text": item["text"], "choices": item["choices"]}, ensure_ascii=False)
        for number, item in enumerate(items, start=1)
    ]
    answer = ai_client.chat_json(
        _SYSTEM_PROMPT.format(target=_NAMES[target]),
        f"Translate into {_NAMES[target]}:\n" + "\n".join(lines),
        _SCHEMA,
        num_ctx=4096,
    )
    try:
        return {
            int(item["number"]): {
                "text": str(item.get("text") or "").strip(),
                "choices": [str(choice).strip() for choice in item.get("choices") or []],
            }
            for item in answer["items"]
        }
    except (KeyError, TypeError, ValueError, AttributeError):
        return {}  # treated like a wrong answer: those items are asked again


def _good_text(item: dict, answer: Optional[dict], target: str) -> Optional[str]:
    """The answer's text if it's really translated (the model sometimes
    copies a question back unchanged), "" when there was no text to translate."""
    if not item["text"]:
        return ""
    if answer and answer["text"] != item["text"].strip() and _in_language(answer["text"], target):
        return answer["text"]
    return None


def _good_choices(item: dict, answer: Optional[dict], target: str) -> Optional[List[str]]:
    if not answer or len(answer["choices"]) != len(item["choices"]):
        return None
    if all(_in_language(choice, target) for choice in answer["choices"]):
        return answer["choices"]
    return None


def _retry(items: List[dict], indexes: List[int], texts: list, choices: list, target: str) -> None:
    """One more request for the texts that failed in this batch, and one for
    the choices that failed - each choice as its own line."""
    redo_text = [i for i in indexes if texts[i] is None]
    answers = _ask([{"text": items[i]["text"], "choices": []} for i in redo_text], target)
    for number, i in enumerate(redo_text, start=1):
        texts[i] = _good_text(items[i], answers.get(number), target)

    redo_choices = [i for i in indexes if choices[i] is None]
    singles = [(i, choice) for i in redo_choices for choice in items[i]["choices"]]
    answers = _ask([{"text": choice, "choices": []} for _i, choice in singles], target)
    parts: Dict[int, list] = {i: [] for i in redo_choices}
    for number, (i, choice) in enumerate(singles, start=1):
        parts[i].append(_good_text({"text": choice}, answers.get(number), target))
    for i in redo_choices:
        choices[i] = parts[i] if parts[i] and all(parts[i]) else None


def translate(items: List[dict], target: str) -> Tuple[List[Optional[dict]], int]:
    """Translates [{"text", "choices"}] into `target` ("en" or "ar").
    Returns (one {"text", "choices"} or None per item, in order; how many
    couldn't be translated). Raises AIError when the model can't be used at
    all; once something is translated, running out of requests just leaves
    the rest untranslated."""
    if target not in _NAMES:
        raise ValueError("target must be en or ar")
    texts: List[Optional[str]] = [None] * len(items)
    choices: List[Optional[List[str]]] = [None] * len(items)
    for start in range(0, len(items), _BATCH):
        batch = list(range(start, min(start + _BATCH, len(items))))
        try:
            answers = _ask([items[i] for i in batch], target)
            for number, i in enumerate(batch, start=1):
                texts[i] = _good_text(items[i], answers.get(number), target)
                choices[i] = _good_choices(items[i], answers.get(number), target)
            if any(texts[i] is None or choices[i] is None for i in batch):
                _retry(items, batch, texts, choices, target)
        except AIError:  # includes AIRateLimited
            if start == 0 and all(text is None for text in texts):
                raise  # nothing translated yet - say why
            break

    results: List[Optional[dict]] = [
        {"text": text, "choices": choice} if text is not None and choice is not None else None
        for text, choice in zip(texts, choices)
    ]
    return results, sum(1 for result in results if result is None)


__all__ = ["translate", "AIError", "AIRateLimited"]

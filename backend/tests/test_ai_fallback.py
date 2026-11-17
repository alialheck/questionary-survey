"""OpenRouter's free fallback models when an answer is unusable: a model
that answers HTTP 200 with an error, no choices, no content or no JSON
object (a <think> block, prose, JSON cut off at max_tokens) is passed over
for the next free model at once, as a busy one is - so Gemma busy, Gemma
busy, a bad Nemotron answer and a good ERNIE answer still translate.

No network and no real waiting: requests.post and time.sleep are mocked."""

import json
import unittest
from unittest.mock import MagicMock, patch

from app import ai_client, ollama_translate

GEMMA_26B = "google/gemma-4-26b-a4b-it:free"
GEMMA_31B = "google/gemma-4-31b-it:free"
NEMOTRON = "nvidia/nemotron-3.5-super-vl:free"
ERNIE = "baidu/ernie-5.5-flash-preview:free"
FALLBACKS = [GEMMA_31B, NEMOTRON, ERNIE]
ALL_MODELS = [GEMMA_26B] + FALLBACKS

ERNIE_ANSWER = {"items": [{"number": 1, "text": "نعم", "choices": []}]}


# ---- OpenRouter-shaped fake responses -------------------------------------------


def _reply(body, status=200):
    response = MagicMock(status_code=status, text="", headers={})
    response.json.return_value = body
    return response


def _answer(content, finish_reason="stop"):
    return _reply({"choices": [{"message": {"content": content}, "finish_reason": finish_reason}]})


def _busy(model):
    """A 429 from the upstream provider's shared free pool."""
    return _reply({"error": {"message": "Provider returned error", "code": 429, "metadata": {
        "raw": f"{model} is temporarily rate-limited upstream. Please retry shortly.",
        "limit_source": "upstream_provider_shared_pool"}}}, 429)


def _error_in_body(message="Provider returned error"):
    """HTTP 200, but the body is an error."""
    return _reply({"error": {"message": message, "code": 502}})


def _account_limit(message="Rate limit exceeded: free-models-per-day. Add 10 credits to unlock 1000 free model requests per day"):
    """OpenRouter's own limit on this account (no "upstream" anywhere)."""
    return _reply({"error": {"message": message, "code": 429, "metadata": {"headers": {"X-RateLimit-Limit": "50"}}}}, 429)


def _unusable_answers():
    """(what's wrong, the HTTP 200 reply, what the error message must contain)."""
    return [
        ("an error object in the body", _error_in_body("Provider returned error"), "Provider returned error"),
        ("an empty list of choices", _reply({"choices": []}), "usable"),
        ("no choices at all", _reply({"id": "gen-1", "object": "chat.completion"}), "usable"),
        ("null content", _answer(None), "usable"),
        ("empty content", _answer(""), "usable"),
        ("prose and no JSON", _answer("Sorry, I can't translate that."), "usable"),
        ("only a <think> block", _answer("<think>They want {items} with a {number} each.</think>"), "usable"),
        ("JSON cut off at max_tokens", _answer('{"items": [{"number": 1, "text": "نع', "length"), "usable"),
        # A whole first item inside the cut-off object is not the answer.
        ("JSON cut off after a whole item", _answer('{"items": [{"number": 1, "text": "نعم", "choices": []}, {"num',
                                                    "length"), "usable"),
        ("a JSON array", _answer('["نعم", "لا"]'), "usable"),
    ]


# ---- _json_from ------------------------------------------------------------------


class JsonFromTest(unittest.TestCase):
    def test_no_text_is_not_json(self):
        for text in (None, "", "   \n"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                ai_client._json_from(text)

    def test_a_think_block_before_the_json_is_skipped(self):
        cases = {
            "plain reasoning": ('<think>I need to translate it.</think>\n{"ok": 1}', {"ok": 1}),
            "braces that aren't JSON": ('<think>Answer as {items: [...]} with a {number}.</think>{"items": []}',
                                        {"items": []}),
            "a JSON object of its own": ('<think>The schema is {"type": "object"}.</think>\n\n{"items": [{"number": 1}]}',
                                         {"items": [{"number": 1}]}),
            "then code fences": ('<think>Plan: {a}</think>\n```json\n{"ok": true}\n```', {"ok": True}),
        }
        for name, (text, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(ai_client._json_from(text), expected)

    def test_code_fences_are_read(self):
        cases = {
            "json fence": ('```json\n{"a": 1}\n```', {"a": 1}),
            "json fence with prose": ('Sure!\n```json\n{"a": {"b": [1, 2]}}\n```\nDone.', {"a": {"b": [1, 2]}}),
            "bare fence": ('```\n{"text": "نعم"}\n```', {"text": "نعم"}),
        }
        for name, (text, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(ai_client._json_from(text), expected)

    def test_prose_around_the_object_is_ignored(self):
        cases = {
            "before": ('Here is the translation:\n{"text": "نعم"}', {"text": "نعم"}),
            "after": ('{"text": "نعم"}\nI kept the numbers as they were.', {"text": "نعم"}),
            "both": ('Here you go: {"a": 1}. Hope that helps!', {"a": 1}),
            "after, with braces": ('Here you go: {"a": 1} - note that {number} is the item index.', {"a": 1}),
        }
        for name, (text, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(ai_client._json_from(text), expected)

    def test_a_stray_brace_before_the_object_is_skipped(self):
        cases = {
            "a template": ('Format: {number, text, choices}\n{"items": []}', {"items": []}),
            "the first valid object wins": ('{not json} {"a": 1} {"b": 2}', {"a": 1}),
            "nested objects stay whole": ('{oops} {"items": [{"number": 1, "choices": []}]}',
                                          {"items": [{"number": 1, "choices": []}]}),
        }
        for name, (text, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(ai_client._json_from(text), expected)

    def test_an_array_or_a_bare_value_is_not_an_object(self):
        for text in ('[1, 2, 3]', '["نعم", "لا"]', '```json\n[1, 2]\n```', '42', '"just a string"', 'true', 'null'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                ai_client._json_from(text)

    def test_json_cut_off_is_not_json(self):
        for text in ('{"items": [{"number": 1, "text": "نع', '{"a": 1', '<think>{"a": 1}</think>{"b": '):
            with self.subTest(text=text), self.assertRaises(ValueError):
                ai_client._json_from(text)


# ---- the OpenRouter path ---------------------------------------------------------


class _OpenRouterCase(unittest.TestCase):
    """OpenRouter with the default free models, unlimited budget, a fake
    sleep, and requests.post answering per model (see openrouter())."""

    def setUp(self):
        for name, value in {"_OPENROUTER": True, "OPENROUTER_API_KEY": "sk-test",
                            "OPENROUTER_MODEL": GEMMA_26B, "OPENROUTER_FALLBACK_MODELS": list(FALLBACKS),
                            "_minute": ai_client.Window(0, 60), "_day": ai_client.Window(0, 86400)}.items():
            patcher = patch.object(ai_client, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        # What happened, in order: a model's name per request, "sleep" per wait.
        self.events = []
        patcher = patch.object(ai_client.time, "sleep", side_effect=lambda *args, **kwargs: self.events.append("sleep"))
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def openrouter(self, replies):
        """Patches requests.post: each model gets its reply from `replies`
        ({model: reply, or [reply, ...] given in turn, the last one
        repeating}). Asking any other model fails the test."""
        self.events.clear()
        self.sleep.reset_mock()
        queues = {model: list(reply) if isinstance(reply, list) else [reply] for model, reply in replies.items()}

        def post(*args, **kwargs):
            model = kwargs["json"]["model"]
            self.events.append(model)
            if model not in queues:
                raise AssertionError(f"{model} should not have been asked")
            queue = queues[model]
            return queue.pop(0) if len(queue) > 1 else queue[0]

        return patch.object(ai_client.requests, "post", side_effect=post)

    def chat(self, replies):
        """chat_json() against `replies`: (its answer, the requests.post mock)."""
        with self.openrouter(replies) as post:
            answer = ai_client.chat_json("Translate faithfully.", "Translate into Arabic: Yes", {"type": "object"})
        self.assert_free_only(post)
        return answer, post

    def chat_error(self, replies):
        """chat_json() against `replies`, which must fail: (the AIError, the mock)."""
        with self.openrouter(replies) as post, self.assertRaises(ai_client.AIError) as caught:
            ai_client.chat_json("Translate faithfully.", "Translate into Arabic: Yes", {"type": "object"})
        self.assertNotIn("sk-test", str(caught.exception))
        self.assert_free_only(post)
        return caught.exception, post

    @staticmethod
    def asked(post):
        return [call.kwargs["json"]["model"] for call in post.call_args_list]

    def assert_free_only(self, post):
        """Every request: one ":free" model from _models(), no "models" list,
        a price of 0 and JSON output. Extra fields are allowed."""
        allowed = ai_client._models()
        for call in post.call_args_list:
            body = call.kwargs["json"]
            self.assertNotIn("models", body)
            self.assertIsInstance(body["model"], str)
            self.assertTrue(body["model"].endswith(":free"), body["model"])
            self.assertIn(body["model"], allowed)
            self.assertEqual(body["provider"]["max_price"], {"prompt": 0, "completion": 0})
            self.assertEqual(body["response_format"], {"type": "json_object"})


class UnusableAnswerFallbackTest(_OpenRouterCase):
    def test_a_usable_first_answer_asks_no_other_model(self):
        answer, post = self.chat({GEMMA_26B: _answer('{"ok": 1}')})
        self.assertEqual(answer, {"ok": 1})
        self.assertEqual(self.asked(post), [GEMMA_26B])
        self.sleep.assert_not_called()

    def test_each_kind_of_unusable_answer_moves_on_to_the_next_model_at_once(self):
        for name, unusable, _message in _unusable_answers():
            with self.subTest(answer=name):
                answer, post = self.chat({GEMMA_26B: unusable, GEMMA_31B: _answer('{"ok": 2}')})
                self.assertEqual(answer, {"ok": 2})
                self.assertEqual(self.asked(post), [GEMMA_26B, GEMMA_31B])
                self.sleep.assert_not_called()

    def test_the_users_case_busy_gemmas_and_a_bad_nemotron_answer_end_with_ernie(self):
        nemotron_answers = {
            "a <think> block and no JSON": _answer(
                "<think>\nThe user wants Arabic. I'll answer {\"items\": [...]} once I have them all.\n</think>"),
            "a <think> block, then JSON cut off": _answer(
                '<think>Translate each {text} into Arabic.</think>\n{"items": [{"number": 1, "text": "نع', "length"),
            "JSON cut off at max_tokens": _answer(
                '{"items": [{"number": 1, "text": "نعم", "choices": []}, {"number": 2, "te', "length"),
            "null content, only reasoning": _reply({"choices": [{"message": {
                "content": None, "reasoning": "The user wants a translation of {items}..."}, "finish_reason": "length"}]}),
        }
        for name, nemotron in nemotron_answers.items():
            with self.subTest(nemotron=name):
                answer, post = self.chat({GEMMA_26B: _busy(GEMMA_26B), GEMMA_31B: _busy(GEMMA_31B),
                                          NEMOTRON: nemotron, ERNIE: _answer(json.dumps(ERNIE_ANSWER, ensure_ascii=False))})
                self.assertEqual(answer, ERNIE_ANSWER)
                self.assertEqual(self.asked(post), [GEMMA_26B, GEMMA_31B, NEMOTRON, ERNIE])
                self.sleep.assert_not_called()  # busy or unusable, the next model is asked at once
                self.assertEqual(post.call_count, 4)
                self.assert_free_only(post)

    def test_a_model_with_an_unusable_answer_is_not_asked_again(self):
        error, post = self.chat_error({GEMMA_26B: _busy(GEMMA_26B), GEMMA_31B: _answer("not JSON"),
                                       NEMOTRON: _answer(None), ERNIE: _busy(ERNIE)})
        self.assertIsInstance(error, ai_client.AIRateLimited)  # the last attempt was a busy model
        self.assertIn("busy for everyone", str(error))
        self.assertEqual(self.events[:4], ALL_MODELS)  # the first round asks every model, without waiting
        self.assertEqual((self.events.count(GEMMA_31B), self.events.count(NEMOTRON)), (1, 1))
        self.assertIn("sleep", self.events)
        after_the_wait = [e for e in self.events[self.events.index("sleep"):] if e != "sleep"]
        self.assertTrue(after_the_wait)
        self.assertTrue(set(after_the_wait) <= {GEMMA_26B, ERNIE}, after_the_wait)  # only the busy ones
        self.assertLessEqual(post.call_count, ai_client._MAX_REQUESTS)

    def test_after_a_wait_only_the_busy_model_is_asked_again(self):
        with patch.object(ai_client, "OPENROUTER_FALLBACK_MODELS", [GEMMA_31B]):
            answer, post = self.chat({GEMMA_26B: _answer("<think>No JSON here.</think>"),
                                      GEMMA_31B: [_busy(GEMMA_31B), _answer('{"ok": 3}')]})
        self.assertEqual(answer, {"ok": 3})
        self.assertEqual(self.events, [GEMMA_26B, GEMMA_31B, "sleep", GEMMA_31B])

    def test_every_extra_model_counts_against_the_request_budget(self):
        replies = {GEMMA_26B: _answer("not JSON"), GEMMA_31B: _answer("not JSON"),
                   NEMOTRON: _answer("not JSON"), ERNIE: _answer('{"ok": 4}')}
        for window, seconds in (("_minute", 60), ("_day", 86400)):
            with self.subTest(window=window), patch.object(ai_client, window, ai_client.Window(2, seconds)):
                self.chat_error(replies)
                self.assertEqual(self.events, [GEMMA_26B, GEMMA_31B])  # chat_json's own count, then one more

        with patch.object(ai_client, "_take_budget", wraps=ai_client._take_budget) as budget:
            answer, post = self.chat({GEMMA_26B: _busy(GEMMA_26B), GEMMA_31B: _answer(None),
                                      NEMOTRON: _answer("not JSON"), ERNIE: _answer('{"ok": 4}')})
        self.assertEqual(answer, {"ok": 4})
        self.assertEqual(budget.call_count, post.call_count)  # one count per request

    def test_unusable_answers_stop_at_the_request_cap(self):
        models = [f"test/model-{number}:free" for number in range(1, 9)]
        with patch.object(ai_client, "OPENROUTER_MODEL", models[0]), \
                patch.object(ai_client, "OPENROUTER_FALLBACK_MODELS", models[1:]):
            error, post = self.chat_error({model: _answer("not JSON") for model in models})
        asked = self.asked(post)
        self.assertLessEqual(len(asked), ai_client._MAX_REQUESTS)
        self.assertGreater(len(asked), 1)
        self.assertEqual(asked, models[:len(asked)])  # in order, each once
        self.sleep.assert_not_called()  # nobody was busy, so there's nothing to wait for
        self.assertNotIsInstance(error, ai_client.AIRateLimited)
        self.assertIn("usable", str(error))


class LastAttemptErrorTest(_OpenRouterCase):
    def test_a_last_busy_answer_says_the_servers_are_busy(self):
        error, post = self.chat_error({GEMMA_26B: _answer("not JSON"), GEMMA_31B: _busy(GEMMA_31B),
                                       NEMOTRON: _busy(NEMOTRON), ERNIE: _busy(ERNIE)})
        self.assertIsInstance(error, ai_client.AIRateLimited)
        self.assertIn("busy for everyone", str(error))
        self.assertEqual(self.events.count(GEMMA_26B), 1)
        self.assertLessEqual(post.call_count, ai_client._MAX_REQUESTS)

    def test_an_unusable_answer_after_a_busy_retry_is_an_error_not_a_rate_limit(self):
        error, _post = self.chat_error({GEMMA_26B: [_busy(GEMMA_26B), _answer("Sorry, no.")],
                                        GEMMA_31B: _answer(None), NEMOTRON: _reply({"choices": []}),
                                        ERNIE: _answer('{"items": [', "length")})
        self.assertEqual(self.events, ALL_MODELS + ["sleep", GEMMA_26B])
        self.assertNotIsInstance(error, ai_client.AIRateLimited)
        self.assertIn("usable", str(error))

    def test_a_last_error_object_is_reported_with_openrouters_message(self):
        error, post = self.chat_error({GEMMA_26B: _error_in_body("Upstream timed out"), GEMMA_31B: _reply({"choices": []}),
                                       NEMOTRON: _answer(None), ERNIE: _error_in_body("Provider returned error")})
        self.assertEqual(self.asked(post), ALL_MODELS)
        self.sleep.assert_not_called()
        self.assertNotIsInstance(error, ai_client.AIRateLimited)
        self.assertIn("Provider returned error", str(error))

    def test_a_last_unusable_answer_without_an_error_object_says_usable(self):
        error, post = self.chat_error({GEMMA_26B: _error_in_body(), GEMMA_31B: _error_in_body(),
                                       NEMOTRON: _error_in_body(), ERNIE: _answer('{"items": [{"num', "length")})
        self.assertEqual(self.asked(post), ALL_MODELS)
        self.assertNotIsInstance(error, ai_client.AIRateLimited)
        self.assertIn("usable", str(error))

    def test_without_fallbacks_an_unusable_answer_fails_at_once(self):
        with patch.object(ai_client, "OPENROUTER_FALLBACK_MODELS", []):
            for name, unusable, message in _unusable_answers():
                with self.subTest(answer=name):
                    error, post = self.chat_error({GEMMA_26B: unusable})
                    self.assertEqual(post.call_count, 1)
                    self.sleep.assert_not_called()
                    self.assertNotIsInstance(error, ai_client.AIRateLimited)
                    self.assertIn(message, str(error))


class UnchangedRulesTest(_OpenRouterCase):
    def test_key_and_credit_problems_stop_at_once_without_fallbacks(self):
        for status, message in ((401, "No auth credentials found"), (403, "Forbidden"), (402, "Insufficient credits")):
            with self.subTest(status=status):
                error, post = self.chat_error({GEMMA_26B: _reply({"error": {"message": message, "code": status}}, status)})
                self.assertEqual(post.call_count, 1)
                self.sleep.assert_not_called()
                self.assertNotIsInstance(error, ai_client.AIRateLimited)

    def test_the_accounts_own_limits_stop_at_once_without_fallbacks(self):
        for message in ("Rate limit exceeded: free-models-per-day", "Rate limit exceeded: free-models-per-min."):
            with self.subTest(message=message):
                error, post = self.chat_error({GEMMA_26B: _account_limit(message)})
                self.assertEqual(post.call_count, 1)
                self.sleep.assert_not_called()
                self.assertIsInstance(error, ai_client.AIRateLimited)

    def test_an_account_problem_after_an_unusable_answer_still_stops_at_once(self):
        for name, problem, rate_limited in (("key refused", _reply({"error": {"message": "No auth", "code": 401}}, 401), False),
                                            ("credits", _reply({"error": {"message": "Credits", "code": 402}}, 402), False),
                                            ("daily limit", _account_limit(), True)):
            with self.subTest(name):
                error, post = self.chat_error({GEMMA_26B: _answer("not JSON"), GEMMA_31B: problem})
                self.assertEqual(self.asked(post), [GEMMA_26B, GEMMA_31B])
                self.sleep.assert_not_called()
                self.assertEqual(isinstance(error, ai_client.AIRateLimited), rate_limited)

    def test_every_request_asks_one_free_model_at_price_zero_for_json(self):
        answer, post = self.chat({GEMMA_26B: _busy(GEMMA_26B), GEMMA_31B: _answer("not JSON"),
                                  NEMOTRON: _error_in_body(), ERNIE: [_busy(ERNIE), _answer('{"ok": 5}')]})
        self.assertEqual(answer, {"ok": 5})
        self.assertGreaterEqual(post.call_count, 5)
        self.assertLessEqual(post.call_count, ai_client._MAX_REQUESTS)
        for call in post.call_args_list:
            body = call.kwargs["json"]
            self.assertIn(body["model"], ALL_MODELS)
            self.assertTrue(body["model"].endswith(":free"))
            self.assertNotIn("models", body)
            self.assertEqual(body["provider"]["max_price"], {"prompt": 0, "completion": 0})
            self.assertEqual(body["response_format"], {"type": "json_object"})

    def test_the_key_never_shows_in_a_message(self):
        scenarios = {
            "every answer unusable": {model: _answer("not JSON") for model in ALL_MODELS},
            "an error object last": {GEMMA_26B: _answer(None), GEMMA_31B: _answer(""), NEMOTRON: _reply({"choices": []}),
                                     ERNIE: _error_in_body()},
            "every model busy": {model: _busy(model) for model in ALL_MODELS},
            "the key refused after an unusable answer": {GEMMA_26B: _answer("not JSON"),
                                                         GEMMA_31B: _reply({"error": {"message": "No auth", "code": 401}}, 401)},
            "credits asked for": {GEMMA_26B: _reply({"error": {"message": "Credits", "code": 402}}, 402)},
            "the account's daily limit": {GEMMA_26B: _account_limit()},
        }
        for name, replies in scenarios.items():
            with self.subTest(name):
                error, _post = self.chat_error(replies)  # chat_error checks the key isn't in the message
                self.assertNotIn("sk-test", repr(error))
        with patch.object(ai_client, "_minute", ai_client.Window(2, 60)):
            error, _post = self.chat_error({model: _answer("not JSON") for model in ALL_MODELS})
        self.assertNotIn("sk-test", repr(error))


class TranslateFallbackTest(_OpenRouterCase):
    def test_a_batch_is_translated_when_the_first_model_answers_unusable_json(self):
        items = [{"text": "Yes", "choices": []},
                 {"text": "How old are you?", "choices": ["Under 18", "18 or older"]}]
        arabic = [{"text": "نعم", "choices": []},
                  {"text": "كم عمرك؟", "choices": ["أقل من 18", "18 أو أكثر"]}]
        fallback = {"items": [{"number": number, **item} for number, item in enumerate(arabic, start=1)]}
        with patch.object(ollama_translate, "_BATCH", 10), \
                self.openrouter({GEMMA_26B: _answer('<think>Item {number} is "Yes".</think>\n{"items": [{"number": 1, "te',
                                                    "length"),
                                 GEMMA_31B: _answer(json.dumps(fallback, ensure_ascii=False))}) as post:
            results, failed = ollama_translate.translate(items, "ar")
        self.assertEqual((results, failed), (arabic, 0))
        self.assertEqual(self.asked(post), [GEMMA_26B, GEMMA_31B])  # one batch, two models, no retries
        self.sleep.assert_not_called()
        self.assert_free_only(post)
        for call in post.call_args_list:
            self.assertIn("How old are you?", json.dumps(call.kwargs["json"]["messages"], ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()

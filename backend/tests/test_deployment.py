"""Cloud deployment: MongoDB storage (the sign-in tests again, on MongoDB),
moving local data into MongoDB, OpenRouter's free models only, the AI
request budget, upload limits and the security settings."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

import mongomock
from fastapi.testclient import TestClient

from app import ai_client, auth, config, kobo_scoring, ollama_translate, storage
from app.main import app
from scripts import migrate_to_mongo
from tests import test_auth as sqlite_auth_tests

ADMIN = sqlite_auth_tests.ADMIN


class _OnMongo:
    """Runs a sign-in test case with MongoDB (mongomock) as the storage."""

    def setUp(self):
        super().setUp()
        self.mongo = mongomock.MongoClient()["test"]
        storage.use_database(self.mongo)
        self.addCleanup(storage.use_database, None)


class MongoSignInRequiredTest(_OnMongo, sqlite_auth_tests.SignInRequiredTest):
    pass


class MongoAdminAccountTest(_OnMongo, sqlite_auth_tests.AdminAccountTest):
    def test_passwords_and_sessions_are_never_stored_in_clear(self):
        self.client().post("/api/auth/signup", json={"username": "field.worker", "password": "secret123"})
        admin = self.signed_in(ADMIN)
        token = admin.cookies.get(auth.SESSION_COOKIE)
        dump = json.dumps([list(self.mongo[name].find()) for name in self.mongo.list_collection_names()], default=str)
        for secret in ("test-admin-pass", "secret123", token):
            self.assertNotIn(secret, dump)


class MongoChangePasswordTest(_OnMongo, sqlite_auth_tests.ChangePasswordTest):
    pass


class MongoForgotPasswordTest(_OnMongo, sqlite_auth_tests.ForgotPasswordTest):
    pass


class MongoAccessRequestTest(_OnMongo, sqlite_auth_tests.AccessRequestTest):
    def test_ids_stay_small_numbers(self):
        self.client().post("/api/auth/signup", json={"username": "first.one", "password": "secret123"})
        self.client().post("/api/auth/signup", json={"username": "second.one", "password": "secret123"})
        ids = sorted(u["id"] for u in self.signed_in(ADMIN).get("/api/users").json()["users"])
        self.assertEqual(ids, [1, 2, 3])


class MongoScoringStorageTest(unittest.TestCase):
    def setUp(self):
        self.mongo = mongomock.MongoClient()["test"]
        storage.use_database(self.mongo)
        self.addCleanup(storage.use_database, None)

    def test_saved_excel_and_typed_scores_round_trip(self):
        self.assertFalse(kobo_scoring.reference_exists())
        kobo_scoring.save_reference(b"excel bytes", "Book1.xlsx")
        data, meta = kobo_scoring.load_reference()
        self.assertEqual(data, b"excel bytes")
        self.assertEqual(meta["original_filename"], "Book1.xlsx")
        kobo_scoring.save_added_scores([{"answer": "نعم", "score": 1.0}])
        self.assertEqual(kobo_scoring.load_added_scores(), [{"answer": "نعم", "score": 1.0}])
        kobo_scoring.delete_added_scores()
        kobo_scoring.delete_reference()
        self.assertEqual(kobo_scoring.load_added_scores(), [])
        self.assertFalse(kobo_scoring.reference_exists())


class MigrationTest(unittest.TestCase):
    """Local SQLite + files -> MongoDB, without deleting anything."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.sqlite = self.folder / "users.sqlite3"
        auth_patch = patch.object(auth, "USERS_DB_PATH", self.sqlite)
        auth_patch.start()
        self.addCleanup(auth_patch.stop)
        auth._ready = False
        self.addCleanup(setattr, auth, "_ready", False)
        auth.request_access("field.worker", "secret123")
        auth.set_status(2, "approved", "test.admin")
        self.token = auth.login("field.worker", "secret123", "test")
        auth.request_reset("field.worker", "test")
        scoring = self.folder / "scoring"
        scoring.mkdir()
        (scoring / "reference.xlsx").write_bytes(b"excel")
        (scoring / "reference.meta.json").write_text(json.dumps({"original_filename": "Book1.xlsx", "uploaded_at": "2026-11-06"}))
        (scoring / "added_scores.json").write_text(json.dumps([{"answer": "نعم", "score": 1}]), encoding="utf-8")
        self.scoring = scoring
        self.mongo = mongomock.MongoClient()["test"]

    def test_dry_run_writes_nothing(self):
        report = migrate_to_mongo.migrate(self.mongo, self.sqlite, self.scoring, dry_run=True)
        self.assertEqual(report["users"]["copied"], 2)
        self.assertEqual(self.mongo.list_collection_names(), [])

    def test_everything_arrives_and_the_app_uses_it(self):
        report = migrate_to_mongo.migrate(self.mongo, self.sqlite, self.scoring)
        self.assertEqual((report["users"]["copied"], report["sessions"]["copied"], report["password_resets"]["copied"],
                          report["scoring"]["copied"]), (2, 1, 1, 2))
        self.assertEqual(report["problems"], [])
        # Local data is still there.
        with closing(sqlite3.connect(self.sqlite)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 2)
        self.assertTrue((self.scoring / "reference.xlsx").exists())

        storage.use_database(self.mongo)
        self.addCleanup(storage.use_database, None)
        auth._ready = False
        self.assertEqual(auth.user_for_session(self.token)["username"], "field.worker")  # still signed in
        auth.login("test.admin", "test-admin-pass", "test")
        self.assertEqual(kobo_scoring.load_reference()[0], b"excel")
        self.assertEqual(kobo_scoring.load_added_scores(), [{"answer": "نعم", "score": 1}])
        self.assertEqual(auth.request_access("next.person", "secret123")["id"], 3)  # numbering carries on

    def test_running_it_twice_changes_nothing(self):
        migrate_to_mongo.migrate(self.mongo, self.sqlite, self.scoring)
        report = migrate_to_mongo.migrate(self.mongo, self.sqlite, self.scoring)
        self.assertEqual(sum(report[name]["copied"] for name in ("users", "sessions", "password_resets", "scoring")), 0)
        self.assertEqual(self.mongo["users"].count_documents({}), 2)

    def test_a_clashing_username_is_reported_not_overwritten(self):
        self.mongo["users"].insert_one({"_id": 7, "username": "Field.Worker", "username_key": "field.worker"})
        report = migrate_to_mongo.migrate(self.mongo, self.sqlite, self.scoring)
        self.assertEqual(len(report["problems"]), 1)
        self.assertEqual(self.mongo["users"].find_one({"_id": 7})["username"], "Field.Worker")


def _openrouter_reply(content, status=200):
    response = MagicMock(status_code=status, text="")
    response.json.return_value = {"choices": [{"message": {"content": content}}]}
    return response


class OpenRouterTest(unittest.TestCase):
    def setUp(self):
        for name, value in {"_OPENROUTER": True, "OPENROUTER_API_KEY": "sk-test",
                            "OPENROUTER_MODEL": "google/gemma-4-26b-a4b-it:free", "OPENROUTER_FALLBACK_MODELS": [],
                            "_minute": ai_client.Window(0, 60), "_day": ai_client.Window(0, 86400)}.items():
            patcher = patch.object(ai_client, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_asks_the_free_model_only_and_never_a_paid_one(self):
        with patch.object(ai_client.requests, "post", return_value=_openrouter_reply('{"ok": true}')) as post:
            self.assertEqual(ai_client.chat_json("Rules", "Question", {"type": "object"}), {"ok": True})
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["model"], "google/gemma-4-26b-a4b-it:free")
        self.assertNotIn("models", body)
        self.assertEqual(body["provider"]["max_price"], {"prompt": 0, "completion": 0})
        self.assertEqual([m["role"] for m in body["messages"]], ["user"])
        self.assertIn("Rules", body["messages"][0]["content"])
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer sk-test")
        self.assertTrue(post.call_args.kwargs["timeout"])

    def test_a_paid_model_is_refused_before_any_request(self):
        with patch.object(ai_client, "OPENROUTER_MODEL", "google/gemma-3-27b-it"), \
                patch.object(ai_client.requests, "post") as post:
            with self.assertRaises(ai_client.AIError):
                ai_client.chat_json("s", "u", {})
        post.assert_not_called()

    def test_json_in_code_fences_is_read(self):
        with patch.object(ai_client.requests, "post", return_value=_openrouter_reply('Sure!\n```json\n{"a": 1}\n```')):
            self.assertEqual(ai_client.chat_json("s", "u", {}), {"a": 1})

    def test_errors_become_clear_messages(self):
        for status, kind in ((429, ai_client.AIRateLimited), (402, ai_client.AIError), (401, ai_client.AIError), (500, ai_client.AIError)):
            with patch.object(ai_client.requests, "post", return_value=_openrouter_reply("", status)):
                with self.assertRaises(kind):
                    ai_client.chat_json("s", "u", {})

    def test_timeouts_and_lost_connections_become_clear_messages(self):
        for failure in (ai_client.requests.Timeout(), ai_client.requests.ConnectionError()):
            with patch.object(ai_client.requests, "post", side_effect=failure):
                with self.assertRaises(ai_client.AIError) as caught:
                    ai_client.chat_json("s", "u", {})
            self.assertNotIsInstance(caught.exception, ai_client.AIRateLimited)

    def test_no_key_stops_before_any_request(self):
        with patch.object(ai_client, "OPENROUTER_API_KEY", ""), patch.object(ai_client.requests, "post") as post:
            with self.assertRaises(ai_client.AIError):
                ai_client.chat_json("s", "u", {})
        post.assert_not_called()

    def test_an_error_inside_a_200_answer_is_reported(self):
        reply = MagicMock(status_code=200, text="")
        reply.json.return_value = {"error": {"message": "Provider returned error"}}
        with patch.object(ai_client.requests, "post", return_value=reply):
            with self.assertRaises(ai_client.AIError) as caught:
                ai_client.chat_json("s", "u", {})
        self.assertIn("Provider returned error", str(caught.exception))

    def test_the_key_never_shows_in_a_message(self):
        failures = [_openrouter_reply("", status) for status in (401, 402, 404, 429, 500)]
        failures += [_openrouter_reply("not json"), ai_client.requests.Timeout(), ai_client.requests.ConnectionError()]
        for failure in failures:
            effect = {"side_effect": failure} if isinstance(failure, Exception) else {"return_value": failure}
            with patch.object(ai_client.requests, "post", **effect):
                with self.assertRaises(ai_client.AIError) as caught:
                    ai_client.chat_json("s", "u", {})
            self.assertNotIn("sk-test", str(caught.exception))

    def test_the_request_budget_stops_before_the_account_limit(self):
        with patch.object(ai_client, "_minute", ai_client.Window(2, 60)), \
                patch.object(ai_client.requests, "post", return_value=_openrouter_reply("{}")) as post:
            ai_client.chat_json("s", "u", {})
            ai_client.chat_json("s", "u", {})
            with self.assertRaises(ai_client.AIRateLimited):
                ai_client.chat_json("s", "u", {})
        self.assertEqual(post.call_count, 2)

    @staticmethod
    def _limited(message, metadata=None):
        response = MagicMock(status_code=429, text="", headers={})
        response.json.return_value = {"error": {"message": message, "code": 429, "metadata": metadata or {}}}
        return response

    def _busy(self):
        return self._limited("Provider returned error", {
            "raw": "google/gemma-4-26b-a4b-it:free is temporarily rate-limited upstream.",
            "limit_source": "upstream_provider_shared_pool"})

    def test_a_busy_free_pool_is_retried_and_then_answers(self):
        with patch.object(ai_client.time, "sleep") as sleep, \
                patch.object(ai_client.requests, "post", side_effect=[self._busy(), _openrouter_reply('{"ok": 1}')]) as post:
            self.assertEqual(ai_client.chat_json("s", "u", {}), {"ok": 1})
        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once()

    def test_a_pool_that_stays_busy_says_so_after_a_few_tries(self):
        with patch.object(ai_client.time, "sleep"), \
                patch.object(ai_client.requests, "post", return_value=self._busy()) as post:
            with self.assertRaises(ai_client.AIRateLimited) as caught:
                ai_client.chat_json("s", "u", {})
        self.assertEqual(post.call_count, len(ai_client._RETRY_WAITS) + 1)
        self.assertIn("busy for everyone", str(caught.exception))

    def test_retries_count_against_the_request_budget(self):
        with patch.object(ai_client, "_minute", ai_client.Window(2, 60)), patch.object(ai_client.time, "sleep"), \
                patch.object(ai_client.requests, "post", return_value=self._busy()) as post:
            with self.assertRaises(ai_client.AIRateLimited):
                ai_client.chat_json("s", "u", {})
        self.assertEqual(post.call_count, 2)

    def test_the_accounts_own_daily_limit_is_not_retried(self):
        with patch.object(ai_client.time, "sleep") as sleep, \
                patch.object(ai_client.requests, "post",
                             return_value=self._limited("Rate limit exceeded: free-models-per-day.")) as post:
            with self.assertRaises(ai_client.AIRateLimited) as caught:
                ai_client.chat_json("s", "u", {})
        self.assertEqual(post.call_count, 1)
        sleep.assert_not_called()
        self.assertIn("tomorrow", str(caught.exception))

    def test_a_free_fallback_answers_when_the_model_is_busy(self):
        fallbacks = ["google/gemma-4-31b-it:free", "nvidia/nemotron-3.5-super-vl:free"]
        with patch.object(ai_client, "OPENROUTER_FALLBACK_MODELS", fallbacks), patch.object(ai_client.time, "sleep") as sleep,                 patch.object(ai_client.requests, "post",
                             side_effect=[self._busy(), self._busy(), _openrouter_reply('{"ok": 2}')]) as post:
            self.assertEqual(ai_client.chat_json("s", "u", {}), {"ok": 2})
        asked = [c.kwargs["json"]["model"] for c in post.call_args_list]
        self.assertEqual(asked, ["google/gemma-4-26b-a4b-it:free"] + fallbacks)
        sleep.assert_not_called()  # the next model is asked at once
        for call in post.call_args_list:
            self.assertNotIn("models", call.kwargs["json"])
            self.assertEqual(call.kwargs["json"]["provider"]["max_price"], {"prompt": 0, "completion": 0})

    def test_a_withdrawn_model_moves_on_to_the_fallback(self):
        with patch.object(ai_client, "OPENROUTER_FALLBACK_MODELS", ["baidu/ernie-5.5-flash-preview:free"]),                 patch.object(ai_client.requests, "post", side_effect=[_openrouter_reply("", 404), _openrouter_reply('{"ok": 3}')]):
            self.assertEqual(ai_client.chat_json("s", "u", {}), {"ok": 3})

    def test_a_paid_fallback_is_refused_before_any_request(self):
        with patch.object(ai_client, "OPENROUTER_FALLBACK_MODELS", ["openai/gpt-4o"]),                 patch.object(ai_client.requests, "post") as post:
            with self.assertRaises(ai_client.AIError) as caught:
                ai_client.chat_json("s", "u", {})
        post.assert_not_called()
        self.assertIn("openai/gpt-4o", str(caught.exception))

    def test_every_model_busy_stops_at_the_request_cap(self):
        fallbacks = ["a/one:free", "b/two:free", "c/three:free"]
        with patch.object(ai_client, "OPENROUTER_FALLBACK_MODELS", fallbacks), patch.object(ai_client.time, "sleep"),                 patch.object(ai_client.requests, "post", return_value=self._busy()) as post:
            with self.assertRaises(ai_client.AIRateLimited) as caught:
                ai_client.chat_json("s", "u", {})
        self.assertEqual(post.call_count, ai_client._MAX_REQUESTS)
        self.assertIn("busy for everyone", str(caught.exception))

    def test_the_accounts_limit_does_not_spill_onto_the_fallbacks(self):
        with patch.object(ai_client, "OPENROUTER_FALLBACK_MODELS", ["a/one:free"]),                 patch.object(ai_client.requests, "post",
                             return_value=self._limited("Rate limit exceeded: free-models-per-min.")) as post:
            with self.assertRaises(ai_client.AIRateLimited):
                ai_client.chat_json("s", "u", {})
        self.assertEqual(post.call_count, 1)

    def test_translation_keeps_what_it_got_when_the_budget_runs_out(self):
        calls = []

        def ask(items, target):
            calls.append(1)
            if len(calls) > 1:
                raise ai_client.AIRateLimited("limit")
            return {1: {"text": "نعم", "choices": []}}

        with patch.object(ollama_translate, "_BATCH", 1), patch.object(ollama_translate, "_ask", ask):
            results, failed = ollama_translate.translate([{"text": "Yes", "choices": []}, {"text": "No", "choices": []}], "ar")
        self.assertEqual((results[0]["text"], results[1], failed), ("نعم", None, 1))


class LocalOllamaTest(unittest.TestCase):
    """AI_PROVIDER=ollama still talks to the local server, as before."""

    def setUp(self):
        for name, value in {"_OPENROUTER": False, "OPENROUTER_API_KEY": "sk-test",
                            "_minute": ai_client.Window(0, 60), "_day": ai_client.Window(0, 86400)}.items():
            patcher = patch.object(ai_client, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_asks_the_local_server_with_its_json_schema(self):
        reply = MagicMock(status_code=200, text="")
        reply.json.return_value = {"message": {"content": '{"ok": true}'}}
        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
        with patch.object(ai_client.requests, "post", return_value=reply) as post:
            self.assertEqual(ai_client.chat_json("Rules", "Question", schema), {"ok": True})
        self.assertEqual(post.call_args.args[0], f"{ai_client.OLLAMA_URL}/api/chat")
        body = post.call_args.kwargs["json"]
        self.assertEqual((body["model"], body["format"]), (ai_client.OLLAMA_MODEL, schema))
        self.assertNotIn("headers", post.call_args.kwargs)  # the OpenRouter key is never sent to Ollama

    def test_ollama_not_running_is_a_clear_message(self):
        with patch.object(ai_client.requests, "post", side_effect=ai_client.requests.ConnectionError()):
            with self.assertRaises(ai_client.AIError) as caught:
                ai_client.chat_json("s", "u", {})
        self.assertIn("ollama serve", str(caught.exception))


class _SignedInCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patcher = patch.object(auth, "USERS_DB_PATH", Path(folder.name) / "users.sqlite3")
        patcher.start()
        self.addCleanup(patcher.stop)
        auth._ready = False
        auth._failures.clear()
        auth._signups.clear()
        self.addCleanup(setattr, auth, "_ready", False)
        self.client = TestClient(app, follow_redirects=False)
        self.addCleanup(self.client.close)
        self.assertEqual(self.client.post("/api/auth/login", json=ADMIN).status_code, 200)


class LimitsAndValidationTest(_SignedInCase):
    def test_too_big_uploads_are_refused(self):
        from app import main
        with patch.object(main, "_MAX_UPLOAD_BYTES", 10):
            res = self.client.post("/api/pre-post/preview", files={"files": ("big.xlsx", b"x" * 50)})
        self.assertEqual(res.status_code, 413)

    def test_too_many_files_are_refused(self):
        from app import main
        with patch.object(main, "MAX_UPLOAD_FILES", 2):
            res = self.client.post("/api/pre-post/preview", files=[("files", (f"{i}.xlsx", b"x")) for i in range(3)])
        self.assertEqual(res.status_code, 422)

    def test_translate_input_is_checked(self):
        self.assertEqual(self.client.post("/api/pre-post/translate", json={"target": "fr", "items": []}).status_code, 422)
        huge = {"target": "ar", "items": [{"key": "q:1", "text": "x" * 5000}]}
        self.assertEqual(self.client.post("/api/pre-post/translate", json=huge).status_code, 422)
        many = {"target": "ar", "items": [{"key": f"q:{i}", "text": "x"} for i in range(501)]}
        self.assertEqual(self.client.post("/api/pre-post/translate", json=many).status_code, 422)

    def test_one_person_can_only_start_a_few_ai_actions_a_minute(self):
        from app import main
        body = {"target": "ar", "items": [{"key": "q:1", "text": "Yes"}]}
        with patch.object(main, "AI_USER_REQUESTS_PER_MINUTE", 2), patch.dict(main._ai_windows, clear=True), \
                patch.object(ollama_translate, "translate", return_value=([{"text": "نعم", "choices": []}], 0)):
            codes = [self.client.post("/api/pre-post/translate", json=body).status_code for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])

    def test_ai_errors_are_reported_not_crashes(self):
        body = {"target": "ar", "items": [{"key": "q:1", "text": "Yes"}]}
        with patch.object(ollama_translate, "translate", side_effect=ai_client.AIRateLimited("Today's free AI requests are used up.")):
            res = self.client.post("/api/pre-post/translate", json=body)
        self.assertEqual(res.status_code, 429)
        self.assertIn("used up", res.json()["detail"])


class SecuritySettingsTest(_SignedInCase):
    def test_other_sites_get_no_cors_access(self):
        res = self.client.get("/api/auth/me", headers={"Origin": "https://evil.example"})
        self.assertNotIn("access-control-allow-origin", res.headers)

    def test_security_headers(self):
        res = self.client.get("/health")
        self.assertEqual(res.headers["x-content-type-options"], "nosniff")
        self.assertEqual(res.headers["x-frame-options"], "DENY")

    def test_readiness_says_what_is_used_without_secrets(self):
        res = TestClient(app).get("/health/ready")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["storage"], "local")
        self.assertNotIn("key", json.dumps(res.json()).lower().replace("configured", ""))

    def test_readiness_fails_when_mongodb_is_down(self):
        with patch.object(storage, "ping", return_value="ServerSelectionTimeoutError"):
            self.assertEqual(TestClient(app).get("/health/ready").status_code, 503)

    def test_cookie_is_https_only_when_asked(self):
        from app import main
        with patch.object(main, "COOKIE_SECURE", "true"):
            res = TestClient(app).post("/api/auth/login", json=ADMIN)
        self.assertIn("secure", res.headers["set-cookie"].lower())
        self.assertIn("httponly", res.headers["set-cookie"].lower())

    def test_production_refuses_unsafe_cookie_and_cors_settings(self):
        with patch.object(config, "IS_PRODUCTION", True), patch.object(config, "COOKIE_SECURE", "false"):
            self.assertTrue(config.production_problems())
        with patch.object(config, "IS_PRODUCTION", True), patch.object(config, "CORS_ALLOW_ORIGINS", ["*"]):
            self.assertTrue(config.production_problems())
        with patch.object(config, "IS_PRODUCTION", True):
            self.assertEqual(config.production_problems(), [])

    def test_lockout_also_counts_per_username(self):
        for number in range(8):  # a different (faked) address every time
            auth._record_failure(f"10.0.0.{number}", "test.admin")
        with self.assertRaises(auth.TooManyAttempts):
            auth.login("test.admin", "test-admin-pass", "10.0.0.99")


if __name__ == "__main__":
    unittest.main()

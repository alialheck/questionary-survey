"""Authentication hardening: Argon2id hashes (and upgrading old ones), the
one-time admin set-up and production start-up, roles, sessions, CSRF, the
content security policy, sign-up limits and NoSQL-injection attempts."""

import hashlib
import re
import base64
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import mongomock
from fastapi.testclient import TestClient

from app import auth, config, main, storage
from app.main import app

ADMIN = {"username": "test.admin", "password": "test-admin-pass"}


class _Case(unittest.TestCase):
    """An empty users database for every test (SQLite unless use_mongo())."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db_path = Path(folder.name) / "users.sqlite3"
        self.patch(auth, "USERS_DB_PATH", self.db_path)
        auth._ready = False
        auth.admin_created = False
        auth._failures.clear()
        auth._signups.clear()
        self.addCleanup(setattr, auth, "_ready", False)

    def patch(self, target, name, value):
        patcher = patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def use_mongo(self):
        storage.use_database(mongomock.MongoClient()["amel_test"])
        self.addCleanup(storage.use_database, None)
        auth._ready = False

    def client(self, **kwargs):
        client = TestClient(app, follow_redirects=False, **kwargs)
        self.addCleanup(client.close)
        return client

    def signed_in(self, credentials, **kwargs):
        client = self.client(**kwargs)
        res = client.post("/api/auth/login", json=credentials)
        self.assertEqual(res.status_code, 200, res.text)
        return client

    def approved_user(self, username="field.worker", password="secret123"):
        self.assertEqual(self.client().post("/api/auth/signup", json={"username": username, "password": password}).status_code, 201)
        admin = self.signed_in(ADMIN)
        user_id = next(u["id"] for u in admin.get("/api/users").json()["users"] if u["username"] == username)
        admin.post(f"/api/users/{user_id}/approve")
        return user_id, self.signed_in({"username": username, "password": password})


class PasswordHashTest(_Case):
    def test_new_passwords_are_argon2id(self):
        stored = auth.hash_password("correct horse")
        self.assertTrue(stored.startswith("$argon2id$v=19$m=19456,t=2,p=1$"))
        self.assertTrue(auth.verify_password("correct horse", stored))
        self.assertFalse(auth.verify_password("wrong horse", stored))
        self.assertNotEqual(stored, auth.hash_password("correct horse"))  # salted

    def test_broken_or_unknown_hashes_never_match(self):
        for stored in ("", "plain-text", "$argon2id$broken", "md5$abc", None):
            self.assertFalse(auth.verify_password("anything", stored))

    def test_an_old_pbkdf2_password_still_works_and_is_upgraded(self):
        salt = "00" * 16
        digest = hashlib.pbkdf2_hmac("sha256", b"old-secret-1", bytes.fromhex(salt), 1000).hex()
        old_hash = f"pbkdf2_sha256$1000${salt}${digest}"
        store = auth.init_db()
        store.add_user(username="veteran", password_hash=old_hash, role="user", status="approved",
                       requested_at="2026-01-01T00:00:00+00:00")
        self.signed_in({"username": "veteran", "password": "old-secret-1"})
        upgraded = store.user_by_name("veteran")["password_hash"]
        self.assertTrue(upgraded.startswith("$argon2id$"))
        self.signed_in({"username": "veteran", "password": "old-secret-1"})  # and still signs in

    def test_the_stored_admin_password_is_a_hash(self):
        store = auth.init_db()
        stored = store.user_by_name("test.admin")["password_hash"]
        self.assertTrue(stored.startswith("$argon2id$"))
        self.assertNotIn("test-admin-pass", stored)


class AdminSetupTest(_Case):
    def test_no_admin_and_no_password_means_no_default_admin(self):
        self.patch(auth, "ADMIN_PASSWORD", "")
        self.patch(auth, "ADMIN_PASSWORD_HASH", "")
        with self.assertRaises(auth.SetupError) as caught:
            auth.init_db()
        self.assertIn("ADMIN_PASSWORD", str(caught.exception))

    def test_a_short_admin_password_is_refused(self):
        self.patch(auth, "ADMIN_PASSWORD", "short")
        with self.assertRaises(auth.SetupError):
            auth.init_db()

    def test_the_admin_can_come_from_a_ready_hash(self):
        self.patch(auth, "ADMIN_PASSWORD", "")
        self.patch(auth, "ADMIN_PASSWORD_HASH", auth.hash_password("hash-only-pass"))
        self.signed_in({"username": "test.admin", "password": "hash-only-pass"})

    def test_a_malformed_hash_is_refused(self):
        self.patch(auth, "ADMIN_PASSWORD", "")
        self.patch(auth, "ADMIN_PASSWORD_HASH", "not-a-hash")
        with self.assertRaises(auth.SetupError):
            auth.init_db()

    def test_a_username_with_spaces_works_for_the_admin(self):
        self.patch(auth, "ADMIN_USERNAME", "ali al heck")
        self.signed_in({"username": "ali al heck", "password": "test-admin-pass"})
        me = self.signed_in({"username": "Ali Al Heck", "password": "test-admin-pass"}).get("/api/auth/me").json()
        self.assertEqual((me["username"], me["role"]), ("ali al heck", "admin"))

    def test_restarting_with_other_values_never_overwrites_the_admin(self):
        auth.init_db()
        auth._ready = False  # a restart ...
        self.patch(auth, "ADMIN_PASSWORD", "a-different-pass")  # ... with another password set
        self.patch(auth, "ADMIN_USERNAME", "someone.else")
        auth.init_db()
        self.signed_in(ADMIN)
        bad = self.client().post("/api/auth/login", json={"username": "test.admin", "password": "a-different-pass"})
        self.assertEqual(bad.status_code, 400)
        admins = [u for u in auth.list_users() if u["role"] == "admin"]
        self.assertEqual([u["username"] for u in admins], ["test.admin"])

    def test_the_same_in_mongodb(self):
        self.use_mongo()
        auth.init_db()
        auth._ready = False
        self.patch(auth, "ADMIN_PASSWORD", "a-different-pass")
        auth.init_db()
        self.signed_in(ADMIN)
        self.assertEqual(sum(u["role"] == "admin" for u in auth.list_users()), 1)


class StartupTest(_Case):
    def test_without_an_admin_or_a_password_the_app_refuses_to_start(self):
        self.patch(auth, "ADMIN_PASSWORD", "")
        self.patch(auth, "ADMIN_PASSWORD_HASH", "")
        with self.assertRaises(RuntimeError) as caught:
            with TestClient(app):
                pass
        self.assertIn("ADMIN_PASSWORD", str(caught.exception))

    def test_once_the_admin_exists_production_starts_without_the_password(self):
        auth.init_db()  # first start created the admin
        auth._ready = False
        self.patch(auth, "ADMIN_PASSWORD", "")
        self.patch(auth, "ADMIN_PASSWORD_HASH", "")
        self.patch(config, "IS_PRODUCTION", True)
        with TestClient(app) as client:
            self.assertEqual(client.get("/health").status_code, 200)
            self.assertEqual(client.post("/api/auth/login", json=ADMIN).status_code, 200)

    def test_production_first_start_creates_the_admin_from_the_secret(self):
        self.patch(config, "IS_PRODUCTION", True)
        with TestClient(app) as client:
            self.assertTrue(auth.admin_created)
            self.assertEqual(client.post("/api/auth/login", json=ADMIN).status_code, 200)

    def test_unsafe_production_settings_stop_the_start(self):
        self.patch(config, "IS_PRODUCTION", True)
        self.patch(config, "COOKIE_SECURE", "false")
        with self.assertRaises(RuntimeError):
            with TestClient(app):
                pass

    def test_a_database_that_is_down_at_start_does_not_crash_the_app(self):
        with patch.object(auth, "open_store", side_effect=ConnectionError("down")):
            with TestClient(app, follow_redirects=False) as client:
                self.assertEqual(client.get("/health").status_code, 200)
                client.cookies.set(auth.SESSION_COOKIE, "some-session")  # checking it needs the database
                self.assertEqual(client.get("/").status_code, 503)


class RoleTest(_Case):
    def test_sign_up_ignores_any_role_or_status_it_is_sent(self):
        res = self.client().post("/api/auth/signup", json={
            "username": "sneaky", "password": "secret123", "role": "admin", "status": "approved"})
        self.assertEqual(res.status_code, 201)
        refused = self.client().post("/api/auth/login", json={"username": "sneaky", "password": "secret123"})
        self.assertEqual(refused.status_code, 400)
        self.assertIn("waiting", refused.json()["detail"])
        user = next(u for u in self.signed_in(ADMIN).get("/api/users").json()["users"] if u["username"] == "sneaky")
        self.assertEqual((user["role"], user["status"]), ("user", "pending"))

    def test_users_cannot_do_anything_only_the_admin_can(self):
        user_id, user = self.approved_user()
        self.assertEqual(user.get("/api/auth/me").json()["role"], "user")
        for method, path in (("get", "/api/users"), ("post", f"/api/users/{user_id}/approve"),
                             ("post", "/api/users/1/decline"), ("delete", "/api/users/1"),
                             ("post", "/api/resets/1/approve"), ("post", "/api/resets/1/decline"),
                             ("post", "/api/admin/reload")):
            self.assertEqual(getattr(user, method)(path).status_code, 403, path)
        self.assertEqual(user.get("/admin.html").status_code, 303)

    def test_the_admin_can_reload_and_manage(self):
        admin = self.signed_in(ADMIN)
        self.assertEqual(admin.post("/api/admin/reload").status_code, 200)
        self.assertEqual(admin.get("/api/users").status_code, 200)

    def test_the_admin_account_cannot_be_declined_or_deleted(self):
        admin = self.signed_in(ADMIN)
        admin_id = next(u["id"] for u in admin.get("/api/users").json()["users"] if u["role"] == "admin")
        self.assertEqual(admin.post(f"/api/users/{admin_id}/decline").status_code, 400)
        self.assertEqual(admin.delete(f"/api/users/{admin_id}").status_code, 400)
        self.signed_in(ADMIN)


class SessionTest(_Case):
    def test_invalid_credentials_get_one_message(self):
        unknown = self.client().post("/api/auth/login", json={"username": "nobody", "password": "whatever1"})
        wrong = self.client().post("/api/auth/login", json={"username": "test.admin", "password": "whatever1"})
        self.assertEqual((unknown.status_code, wrong.status_code), (400, 400))
        self.assertEqual(unknown.json()["detail"], wrong.json()["detail"])

    def test_a_session_expires(self):
        admin = self.signed_in(ADMIN)
        self.assertEqual(admin.get("/api/auth/me").status_code, 200)
        later = auth._now() + timedelta(days=config.SESSION_DAYS, minutes=1)
        with patch.object(auth, "_now", return_value=later):
            self.assertEqual(admin.get("/api/auth/me").status_code, 401)

    def test_logging_out_kills_the_token_everywhere(self):
        admin = self.signed_in(ADMIN)
        token = admin.cookies.get(auth.SESSION_COOKIE)
        admin.post("/api/auth/logout")
        thief = self.client()
        thief.cookies.set(auth.SESSION_COOKIE, token)
        self.assertEqual(thief.get("/api/auth/me").status_code, 401)

    def test_the_cookie_is_httponly_samesite_and_secure_over_https(self):
        res = self.client(base_url="https://testserver").post("/api/auth/login", json=ADMIN)
        cookie = res.headers["set-cookie"].lower()
        for flag in ("httponly", "samesite=lax", "secure", "path=/", "max-age="):
            self.assertIn(flag, cookie)

    def test_each_sign_in_gets_a_new_token(self):
        first = self.signed_in(ADMIN).cookies.get(auth.SESSION_COOKIE)
        second = self.signed_in(ADMIN).cookies.get(auth.SESSION_COOKIE)
        self.assertNotEqual(first, second)


class CsrfTest(_Case):
    def test_changes_from_another_site_are_refused(self):
        admin = self.signed_in(ADMIN)
        for headers in ({"Origin": "https://evil.example"}, {"Referer": "https://evil.example/page"},
                        {"Origin": "null"}):
            res = admin.post("/api/admin/reload", headers=headers)
            self.assertEqual(res.status_code, 403, headers)
        self.assertEqual(self.client().post("/api/auth/login", json=ADMIN,
                                            headers={"Origin": "https://evil.example"}).status_code, 403)

    def test_this_sites_own_pages_and_non_browser_clients_pass(self):
        admin = self.signed_in(ADMIN)
        for headers in ({"Origin": "http://testserver"}, {"Referer": "http://testserver/index.html"}, {},
                        {"Origin": "https://app.example", "X-Forwarded-Host": "app.example"}):
            self.assertEqual(admin.post("/api/admin/reload", headers=headers).status_code, 200, headers)

    def test_reading_is_never_blocked(self):
        admin = self.signed_in(ADMIN)
        self.assertEqual(admin.get("/api/auth/me", headers={"Origin": "https://evil.example"}).status_code, 200)


class ContentSecurityPolicyTest(_Case):
    def test_only_this_sites_scripts_and_the_pages_own_inline_scripts_run(self):
        res = self.client().get("/login.html")
        policy = res.headers["content-security-policy"]
        script_src = next(part for part in policy.split(";") if part.strip().startswith("script-src"))
        self.assertNotIn("unsafe-inline", script_src)
        self.assertNotIn("unsafe-eval", script_src)
        self.assertIn("frame-ancestors 'none'", policy)
        self.assertIn("object-src 'none'", policy)
        for page in main.FRONTEND_DIR.glob("*.html"):
            for body in re.findall(r"<script>(.*?)</script>", page.read_text(encoding="utf-8"), re.S):
                digest = base64.b64encode(hashlib.sha256(body.replace("\r\n", "\n").encode("utf-8")).digest()).decode()
                self.assertIn(f"'sha256-{digest}'", script_src, page.name)


class SignupLimitTest(_Case):
    def test_one_address_can_only_send_a_few_requests_an_hour(self):
        client = self.client()
        codes = [client.post("/api/auth/signup", json={"username": f"person{n}", "password": "secret123"}).status_code
                 for n in range(6)]
        self.assertEqual(codes, [201] * 5 + [429])

    def test_everyone_together_is_limited_too(self):
        for n in range(auth._SIGNUPS_PER_HOUR):
            auth.request_access(f"user{n}", "secret123", f"10.0.{n}.1")
        with self.assertRaises(auth.TooManyAttempts):
            auth.request_access("one.more", "secret123", "10.9.9.9")

    def test_short_passwords_and_bad_usernames_are_refused(self):
        client = self.client()
        for body in ({"username": "newbie", "password": "1234567"}, {"username": "has space", "password": "secret123"},
                     {"username": "x", "password": "secret123"}, {"username": "<script>", "password": "secret123"}):
            self.assertEqual(client.post("/api/auth/signup", json=body).status_code, 400, body)


class InjectionTest(_Case):
    def test_operator_objects_are_rejected_before_reaching_the_database(self):
        self.use_mongo()
        client = self.client()
        for body in ({"username": {"$ne": ""}, "password": {"$ne": ""}}, {"username": {"$gt": ""}, "password": "x"},
                     {"username": ["test.admin"], "password": "test-admin-pass"}):
            self.assertEqual(client.post("/api/auth/login", json=body).status_code, 422, body)

    def test_operator_like_text_is_just_a_wrong_username(self):
        self.use_mongo()
        res = self.client().post("/api/auth/login", json={"username": '{"$ne": null}', "password": "anything1"})
        self.assertEqual(res.status_code, 400)


class MongoIndexTest(_Case):
    def test_every_lookup_has_an_index(self):
        self.use_mongo()
        auth.init_db()
        db = storage.database()
        users = db["users"].index_information()
        self.assertTrue(any(i["key"] == [("username_key", 1)] and i.get("unique") for i in users.values()))
        for collection, field in (("users", "role"), ("users", "status"), ("sessions", "user_id"),
                                  ("sessions", "expires_at"), ("password_resets", "user_id")):
            keys = [i["key"] for i in db[collection].index_information().values()]
            self.assertIn([(field, 1)], keys, f"{collection}.{field}")


if __name__ == "__main__":
    unittest.main()

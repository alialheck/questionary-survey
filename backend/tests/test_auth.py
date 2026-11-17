"""Sign-in, access requests and the admin's approval, through the real app."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import auth
from app.main import app

ADMIN = {"username": "test.admin", "password": "test-admin-pass"}


class _AuthCase(unittest.TestCase):
    """A fresh users database (with only the admin) for every test."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "users.sqlite3"
        patcher = patch.object(auth, "USERS_DB_PATH", self.db)
        patcher.start()
        self.addCleanup(patcher.stop)
        auth._ready = False
        auth._failures.clear()
        auth._signups.clear()
        self.addCleanup(setattr, auth, "_ready", False)

    def client(self):
        client = TestClient(app, follow_redirects=False)
        self.addCleanup(client.close)
        return client

    def signed_in(self, credentials):
        client = self.client()
        res = client.post("/api/auth/login", json=credentials)
        self.assertEqual(res.status_code, 200, res.text)
        return client

    def approved_user(self, username="field.worker", password="secret123"):
        self.client().post("/api/auth/signup", json={"username": username, "password": password})
        admin = self.signed_in(ADMIN)
        user_id = next(u["id"] for u in admin.get("/api/users").json()["users"] if u["username"] == username)
        admin.post(f"/api/users/{user_id}/approve")
        return user_id, self.signed_in({"username": username, "password": password})


class SignInRequiredTest(_AuthCase):
    def test_pages_send_you_to_sign_in_and_come_back(self):
        res = self.client().get("/scoring.html?x=1")
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res.headers["location"], "/login.html?next=/scoring.html%3Fx%3D1")
        self.assertEqual(self.client().get("/").status_code, 303)

    def test_api_calls_are_refused(self):
        res = self.client().get("/api/scoring/reference")
        self.assertEqual(res.status_code, 401)
        self.assertEqual(self.client().post("/api/admin/reload").status_code, 401)

    def test_sign_in_page_and_its_files_are_open(self):
        client = self.client()
        for path in ("/login.html", "/css/style.css", "/js/login.js", "/img/mark.png", "/health"):
            self.assertEqual(client.get(path).status_code, 200, path)

    def test_paths_that_climb_out_of_the_open_folders_are_not_open(self):
        self.assertFalse(auth_is_public("/js/../scoring.html"))
        self.assertFalse(auth_is_public("/js/..\\scoring.html"))
        self.assertTrue(auth_is_public("/js/session.js"))

    def test_pages_are_never_cached(self):
        # Otherwise the browser could show a page again after signing out.
        admin = self.signed_in(ADMIN)
        for path in ("/", "/scoring.html", "/admin.html"):
            self.assertEqual(admin.get(path).headers.get("cache-control"), "no-store", path)

    def test_signing_in_never_makes_the_browser_clear_its_cache(self):
        # Clear-Site-Data: "cache" can stall a browser for up to a minute.
        res = self.client().post("/api/auth/login", json=ADMIN)
        self.assertIsNone(res.headers.get("clear-site-data"))
        admin = self.signed_in(ADMIN)
        self.assertIsNone(admin.get("/api/auth/me").headers.get("clear-site-data"))

    def test_signed_in_users_skip_the_sign_in_page(self):
        admin = self.signed_in(ADMIN)
        res = admin.get("/login.html")
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res.headers["location"], "/")


def auth_is_public(path):
    from app.main import _is_public
    return _is_public(path)


class AdminAccountTest(_AuthCase):
    def test_admin_signs_in_with_the_given_password(self):
        admin = self.signed_in(ADMIN)
        cookie = admin.cookies.get(auth.SESSION_COOKIE)
        self.assertTrue(cookie)
        self.assertEqual(admin.get("/api/auth/me").json(), {"username": "test.admin", "role": "admin", "pending": 0})
        self.assertEqual(admin.get("/scoring.html").status_code, 200)
        self.assertEqual(admin.get("/admin.html").status_code, 200)

    def test_wrong_password_and_unknown_user_get_the_same_answer(self):
        wrong = self.client().post("/api/auth/login", json={"username": "test.admin", "password": "nope"})
        unknown = self.client().post("/api/auth/login", json={"username": "nobody", "password": "nope"})
        self.assertEqual(wrong.status_code, 400)
        self.assertEqual(wrong.json(), unknown.json())

    def test_passwords_and_sessions_are_never_stored_in_clear(self):
        self.client().post("/api/auth/signup", json={"username": "field.worker", "password": "secret123"})
        admin = self.signed_in(ADMIN)
        token = admin.cookies.get(auth.SESSION_COOKIE)
        with closing(sqlite3.connect(self.db)) as conn:
            dump = "\n".join(conn.iterdump())
        for secret in ("test-admin-pass", "secret123", token):
            self.assertNotIn(secret, dump)

    def test_too_many_wrong_passwords_lock_the_address_out(self):
        client = self.client()
        for _ in range(8):
            client.post("/api/auth/login", json={"username": "test.admin", "password": "nope"})
        res = client.post("/api/auth/login", json=ADMIN)
        self.assertEqual(res.status_code, 429)

    def test_the_admin_cannot_be_declined_or_deleted(self):
        admin = self.signed_in(ADMIN)
        admin_id = admin.get("/api/users").json()["users"][0]["id"]
        self.assertEqual(admin.post(f"/api/users/{admin_id}/decline").status_code, 400)
        self.assertEqual(admin.delete(f"/api/users/{admin_id}").status_code, 400)

    def test_sign_out_ends_the_session(self):
        admin = self.signed_in(ADMIN)
        admin.post("/api/auth/logout")
        self.assertEqual(admin.get("/api/auth/me").status_code, 401)


class ChangePasswordTest(_AuthCase):
    def test_user_changes_their_password(self):
        _user_id, user = self.approved_user()
        other_device = self.signed_in({"username": "field.worker", "password": "secret123"})
        res = user.post("/api/auth/password", json={"current_password": "secret123", "new_password": "newpass99"})
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(user.get("/api/auth/me").status_code, 200)
        self.assertEqual(other_device.get("/api/auth/me").status_code, 401)
        old = self.client().post("/api/auth/login", json={"username": "field.worker", "password": "secret123"})
        self.assertEqual(old.status_code, 400)
        self.signed_in({"username": "field.worker", "password": "newpass99"})

    def test_wrong_current_password_or_short_new_one_is_refused(self):
        admin = self.signed_in(ADMIN)
        wrong = admin.post("/api/auth/password", json={"current_password": "nope", "new_password": "newpass99"})
        self.assertEqual(wrong.status_code, 400)
        short = admin.post("/api/auth/password", json={"current_password": "test-admin-pass", "new_password": "123"})
        self.assertEqual(short.status_code, 400)
        self.signed_in(ADMIN)

    def test_needs_sign_in(self):
        res = self.client().post("/api/auth/password", json={"current_password": "x", "new_password": "yyyyyy"})
        self.assertEqual(res.status_code, 401)


class ForgotPasswordTest(_AuthCase):
    def _request(self, username="field.worker"):
        res = self.client().post("/api/auth/reset-request", json={"username": username})
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()["code"]

    def _complete(self, code, password="brandnew1", username="field.worker"):
        return self.client().post("/api/auth/reset-complete",
                                  json={"username": username, "code": code, "new_password": password})

    def _reset_id(self, admin):
        return admin.get("/api/users").json()["resets"][0]["id"]

    def test_admin_approves_then_the_user_chooses_a_new_password(self):
        _user_id, user = self.approved_user()
        code = self._request()
        admin = self.signed_in(ADMIN)
        self.assertEqual(admin.get("/api/auth/me").json()["pending"], 1)
        self.assertIn("waiting for the admin", self._complete(code).json()["detail"])

        admin.post(f"/api/resets/{self._reset_id(admin)}/approve")
        self.assertEqual(admin.get("/api/auth/me").json()["pending"], 0)
        self.assertEqual(self._complete(code).status_code, 200)
        self.assertEqual(user.get("/api/auth/me").status_code, 401)  # old sessions end
        self.signed_in({"username": "field.worker", "password": "brandnew1"})
        self.assertEqual(admin.get("/api/users").json()["resets"], [])
        self.assertEqual(self._complete(code).status_code, 400)  # the code works once

    def test_only_the_code_holder_can_choose_the_password(self):
        self.approved_user()
        code = self._request()
        admin = self.signed_in(ADMIN)
        admin.post(f"/api/resets/{self._reset_id(admin)}/approve")
        wrong = "00000000" if code != "00000000" else "11111111"
        self.assertEqual(self._complete(wrong).status_code, 400)
        self.signed_in({"username": "field.worker", "password": "secret123"})

    def test_declined_reset_keeps_the_old_password(self):
        self.approved_user()
        code = self._request()
        admin = self.signed_in(ADMIN)
        admin.post(f"/api/resets/{self._reset_id(admin)}/decline")
        self.assertIn("declined", self._complete(code).json()["detail"])
        self.signed_in({"username": "field.worker", "password": "secret123"})

    def test_asking_again_replaces_the_old_code(self):
        self.approved_user()
        first = self._request()
        second = self._request()
        admin = self.signed_in(ADMIN)
        self.assertEqual(len(admin.get("/api/users").json()["resets"]), 1)
        admin.post(f"/api/resets/{self._reset_id(admin)}/approve")
        if first != second:
            self.assertEqual(self._complete(first).status_code, 400)
        self.assertEqual(self._complete(second).status_code, 200)

    def test_unknown_pending_and_admin_accounts_cannot_ask(self):
        self.client().post("/api/auth/signup", json={"username": "newbie", "password": "secret123"})
        for username in ("nobody", "newbie", "test.admin"):
            res = self.client().post("/api/auth/reset-request", json={"username": username})
            self.assertEqual(res.status_code, 400, username)

    def test_only_the_admin_decides(self):
        _user_id, user = self.approved_user()
        self._request()
        reset_id = self._reset_id(self.signed_in(ADMIN))
        self.assertEqual(user.post(f"/api/resets/{reset_id}/approve").status_code, 403)


class AccessRequestTest(_AuthCase):
    def test_signup_needs_only_a_username_and_a_password(self):
        res = self.client().post("/api/auth/signup", json={"username": "field.worker", "password": "secret123"})
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json(), {"status": "pending"})

    def test_a_request_waits_for_the_admin(self):
        self.client().post("/api/auth/signup", json={"username": "field.worker", "password": "secret123"})
        res = self.client().post("/api/auth/login", json={"username": "field.worker", "password": "secret123"})
        self.assertEqual(res.status_code, 400)
        self.assertIn("waiting for the admin", res.json()["detail"])
        self.assertEqual(self.signed_in(ADMIN).get("/api/auth/me").json()["pending"], 1)

    def test_approved_users_get_in_but_not_to_the_admin_page(self):
        _user_id, user = self.approved_user()
        self.assertEqual(user.get("/api/auth/me").json(), {"username": "field.worker", "role": "user"})
        self.assertEqual(user.get("/index.html").status_code, 200)
        res = user.get("/admin.html")
        self.assertEqual(res.status_code, 303)
        self.assertEqual(res.headers["location"], "/")
        self.assertEqual(user.get("/api/users").status_code, 403)

    def test_declined_users_cannot_sign_in(self):
        self.client().post("/api/auth/signup", json={"username": "field.worker", "password": "secret123"})
        admin = self.signed_in(ADMIN)
        user_id = next(u["id"] for u in admin.get("/api/users").json()["users"] if u["role"] == "user")
        admin.post(f"/api/users/{user_id}/decline")
        res = self.client().post("/api/auth/login", json={"username": "field.worker", "password": "secret123"})
        self.assertEqual(res.status_code, 400)
        self.assertIn("declined", res.json()["detail"])

    def test_removing_access_signs_the_user_out(self):
        user_id, user = self.approved_user()
        self.signed_in(ADMIN).post(f"/api/users/{user_id}/decline")
        self.assertEqual(user.get("/api/auth/me").status_code, 401)
        self.assertEqual(user.get("/scoring.html").status_code, 303)

    def test_usernames_are_unique_whatever_the_case(self):
        self.client().post("/api/auth/signup", json={"username": "Field.Worker", "password": "secret123"})
        res = self.client().post("/api/auth/signup", json={"username": "field.worker", "password": "another1"})
        self.assertEqual(res.status_code, 400)
        res = self.client().post("/api/auth/signup", json={"username": "TEST.ADMIN", "password": "another1"})
        self.assertEqual(res.status_code, 400)

    def test_bad_usernames_and_short_passwords_are_refused(self):
        for body in ({"username": "ab", "password": "secret123"},
                     {"username": "has space", "password": "secret123"},
                     {"username": "field.worker", "password": "12345"},
                     {"username": "", "password": ""}):
            self.assertEqual(self.client().post("/api/auth/signup", json=body).status_code, 400, body)


if __name__ == "__main__":
    unittest.main()
